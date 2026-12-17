from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied

from rdrf.services.signup import signup_requiring_onboarding


class SignupTokenAuthentication(TokenAuthentication):
    def authenticate_credentials(self, key):
        user, token = super().authenticate_credentials(key)
        if signup_requiring_onboarding(user):
            raise PermissionDenied("Complete registration before continuing.")
        return user, token
