import jwt
import os
import threading
from jwt import InvalidSignatureError, InvalidTokenError
from typing import Callable, List, Optional
from frontegg.helpers.frontegg_urls import frontegg_urls
from frontegg.helpers.logger import logger
from frontegg.helpers.public_key_cache import PublicKey, PublicKeyCache, parse_key_set, select_public_keys
from frontegg.helpers.retry import retry
from frontegg.common.clients.token_resolvers.authorization_header_resolver import AuthorizationJWTResolver
from frontegg.common.clients.token_resolvers.access_token_resolver import AccessTokenResolver
from frontegg.common.clients.types import AuthHeaderType, IValidateTokenOptions
from frontegg.common import FronteggAuthenticator
from frontegg.helpers.exceptions import InvalidSignatureException, UnauthenticatedException


SIGNATURE_ERRORS = (InvalidSignatureError, InvalidSignatureException)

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
        public_keys = self.__get_public_keys()
        return public_keys[0].pem if public_keys else None

    def __get_public_keys(self) -> List[PublicKey]:
        public_keys = self.__public_key_cache.keys
        is_refreshing = self.__public_key_lock.locked()
        if public_keys and (is_refreshing or not self.__public_key_cache.is_expired()):
            return public_keys

        return self.__refresh_public_keys(public_keys)

    def __refresh_public_keys(self, rejected_keys: List[PublicKey]) -> List[PublicKey]:
        with self.__public_key_lock:
            if self.__public_key_cache.keys is rejected_keys and self.__public_key_cache.can_fetch():
                self.__fetch_into_cache()

            return self.__public_key_cache.keys

    def __fetch_into_cache(self) -> None:
        logger.info('will fetch public keys')
        try:
            key_set = self.fetch_key_set()
            self.__public_key_cache.store(key_set)
        except Exception as e:
            self.__public_key_cache.record_failure()
            logger.error('could not get public keys from frontegg, ' + str(e))

    def fetch_public_key(self) -> str:
        key_set = self.fetch_key_set()
        return parse_key_set(key_set)[0].pem

    def fetch_key_set(self) -> dict:
        if self.__authenticator.should_refresh_vendor_token:
            self.__authenticator.refresh_vendor_token()

        response = self.__authenticator.vendor_session_request.get(
            frontegg_urls.identity_service['jwks'], timeout=3)
        response.raise_for_status()
        return response.json()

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

        resolver = None
        for _resolver in self.__tokenResolvers:
            if _resolver.should_handle(type) is True:
                resolver = _resolver
                break
        if not resolver:
            logger.error("Failed to find token resolver")
            raise UnauthenticatedException()

        def verify(public_key: str):
            return resolver.validate_token(token, public_key, options)

        return self.__verify_with_key_refresh(token, verify)

    def __verify_with_key_refresh(self, token: str, verify: Callable):
        public_keys = self.__get_public_keys()
        if not public_keys:
            logger.error("Failed to get public keys")
            raise UnauthenticatedException()

        try:
            return self.__verify_with_any_key(token, public_keys, verify)
        except SIGNATURE_ERRORS:
            refreshed_keys = self.__refresh_public_keys(public_keys)
            if refreshed_keys is public_keys:
                raise

        return self.__verify_with_any_key(token, refreshed_keys, verify)

    def __verify_with_any_key(self, token: str, public_keys: List[PublicKey], verify: Callable):
        signature_error = None
        for public_key in select_public_keys(public_keys, token):
            try:
                return verify(public_key.pem)
            except SIGNATURE_ERRORS as e:
                signature_error = e

        raise signature_error

    def decode_jwt(self, authorization_header, verify: Optional[bool] = True):
        if not authorization_header:
            raise InvalidTokenError('Authorization headers is missing')
        logger.debug('found authorization header: ' +
                     str(authorization_header))
        jwt_token = authorization_header.replace('Bearer ', '')

        def decode(public_key: Optional[str]):
            return self.__get_jwt_data(jwt_token, verify, public_key)

        if verify:
            decoded = self.__verify_with_key_refresh(jwt_token, decode)
        else:
            decoded = decode(None)
        logger.info('jwt was decoded successfully')
        logger.debug('JWT value - ' + str(decoded))
        return decoded

    @retry(action='decode jwt', total_tries=jwt_decode_retry, retry_delay=jwt_decode_retry_delay)
    def __get_jwt_data(self, jwt_token, verify, public_key):
        if verify:
            return jwt.decode(jwt_token, public_key, algorithms=['RS256'], options={"verify_aud": False})
        return jwt.decode(jwt_token, algorithms=['RS256'], options={"verify_aud": False, "verify_signature": verify})
