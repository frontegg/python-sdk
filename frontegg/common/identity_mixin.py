import jwt
import os
import threading
from jwt import InvalidSignatureError, InvalidTokenError
from typing import Optional
from frontegg.helpers.frontegg_urls import frontegg_urls
from frontegg.helpers.logger import logger
from frontegg.helpers.public_key_cache import PublicKeyCache
from frontegg.helpers.retry import retry
from frontegg.common.clients.token_resolvers.authorization_header_resolver import AuthorizationJWTResolver
from frontegg.common.clients.token_resolvers.access_token_resolver import AccessTokenResolver
from frontegg.common.clients.types import AuthHeaderType, IValidateTokenOptions
from frontegg.common import FronteggAuthenticator
from frontegg.helpers.exceptions import InvalidSignatureException, UnauthenticatedException


jwt_decode_retry = os.environ.get('FRONTEGG_JWT_DECODE_RETRY') or '1'
jwt_decode_retry = int(jwt_decode_retry)
jwt_decode_retry_delay = os.environ.get('FRONTEGG_JWT_DECODE_RETRY_DELAY_MS') or '0'
jwt_decode_retry_delay = float(jwt_decode_retry_delay) / 1000


class IdentityClientMixin:
    __tokenResolvers = []

    def __init__(self, authenticator: FronteggAuthenticator):
        self.__authenticator = authenticator;
        self.__tokenResolvers = [AuthorizationJWTResolver(), AccessTokenResolver(authenticator)]
        self.__public_key_cache = PublicKeyCache()
        self.__public_key_lock = threading.Lock()

    def get_public_key(self) -> Optional[str]:
        if self.__public_key_cache.key:
            return self.__public_key_cache.key

        return self.__refresh_public_key(None)

    def __refresh_public_key(self, rejected_key: Optional[str]) -> Optional[str]:
        with self.__public_key_lock:
            if self.__public_key_cache.key == rejected_key and self.__public_key_cache.can_fetch():
                self.__fetch_into_cache()

            return self.__public_key_cache.key

    def __fetch_into_cache(self) -> None:
        logger.info('will fetch public key')
        try:
            public_key = self.fetch_public_key()
            self.__public_key_cache.store(public_key)
        except Exception as e:
            self.__public_key_cache.record_failure()
            logger.error('could not get public key from frontegg, ' + str(e))

    def fetch_public_key(self) -> str:
        if self.__authenticator.should_refresh_vendor_token:
            self.__authenticator.refresh_vendor_token()

        response = self.__authenticator.vendor_session_request.get(
            frontegg_urls.identity_service['vendor_config'], timeout=3)
        response.raise_for_status()
        data = response.json()
        return data.get('publicKey')

    def validate_identity_on_token(
            self,
            token,
            options: Optional[IValidateTokenOptions] = None,
            type=AuthHeaderType.JWT.value
    ):
        if type == AuthHeaderType.JWT.value:
            try:
                token = token.replace("Bearer ", "")
            except:
                logger.error("Failed to extract token - ", token)

        public_key = self.get_public_key()
        if not public_key:
            logger.error("Failed to get public key")
            raise UnauthenticatedException()

        resolver = None
        for _resolver in self.__tokenResolvers:
            if _resolver.should_handle(type) is True:
                resolver = _resolver
                break
        if not resolver:
            logger.error("Failed to find token resolver")
            raise UnauthenticatedException()

        try:
            return resolver.validate_token(token, public_key, options)
        except InvalidSignatureException:
            refreshed_key = self.__refresh_public_key(public_key)
            if refreshed_key == public_key:
                raise

        return resolver.validate_token(token, refreshed_key, options)

    def decode_jwt(self, authorization_header, verify: Optional[bool] = True):
        if not authorization_header:
            raise InvalidTokenError('Authorization headers is missing')
        logger.debug('found authorization header: ' +
                     str(authorization_header))
        jwt_token = authorization_header.replace('Bearer ', '')
        public_key = self.get_public_key()
        logger.debug('got public key' + str(public_key))
        if verify and not public_key:
            raise UnauthenticatedException()

        try:
            decoded = self.__get_jwt_data(jwt_token, verify, public_key)
        except InvalidSignatureError:
            refreshed_key = self.__refresh_public_key(public_key)
            if refreshed_key == public_key:
                raise
            decoded = self.__get_jwt_data(jwt_token, verify, refreshed_key)
        logger.info('jwt was decoded successfully')
        logger.debug('JWT value - ' + str(decoded))
        return decoded

    @retry(action='decode jwt', total_tries=jwt_decode_retry, retry_delay=jwt_decode_retry_delay)
    def __get_jwt_data(self, jwt_token, verify, public_key):
        if verify:
            return jwt.decode(jwt_token, public_key, algorithms=['RS256'], options={"verify_aud": False})
        return jwt.decode(jwt_token, algorithms=['RS256'], options={"verify_aud": False, "verify_signature": verify})
