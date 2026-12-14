from django.contrib.auth import get_user_model

User = get_user_model()

class EmailBackend:
    def authenticate(self, request, email=None, password=None, **kwargs):
        if email is None:
            email = kwargs.get('username')

        if not email:
            return None

        try:
            # Emails are stored with their original local-part casing, so match
            # case-insensitively to avoid rejecting valid credentials.
            user = User.objects.get(email__iexact=email.strip())

            if user.check_password(password):
                return user

        except User.DoesNotExist:
            return None
        
    def get_user(self, user_id):
        try:
            return User.objects.get(pk=user_id)
        
        except User.DoesNotExist:
            return None
        