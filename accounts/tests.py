import re

from django.core import mail
from django.core.mail.backends.base import BaseEmailBackend
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User


class FailingEmailBackend(BaseEmailBackend):
    """Simulates an SMTP outage so failure handling can be tested."""

    def send_messages(self, email_messages):
        raise OSError("SMTP unavailable")


class PasswordResetFlowTests(TestCase):
    """End-to-end coverage for the password reset feature."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="client@example.com",
            password="OldPassword123!",
            first_name="Test",
            last_name="Client",
        )

    def test_password_reset_form_renders(self):
        response = self.client.get(reverse("accounts:password_reset"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/password_reset_form.html")

    def test_unknown_email_does_not_send_mail_but_shows_done(self):
        response = self.client.post(
            reverse("accounts:password_reset"), {"email": "nobody@example.com"}
        )
        self.assertRedirects(response, reverse("accounts:password_reset_done"))
        self.assertEqual(len(mail.outbox), 0)

    def test_valid_email_sends_reset_link_that_works(self):
        response = self.client.post(
            reverse("accounts:password_reset"), {"email": self.user.email}
        )
        self.assertRedirects(response, reverse("accounts:password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)

        body = mail.outbox[0].body
        match = re.search(r"https?://[^\s]+/accounts/reset/[^\s]+", body)
        self.assertIsNotNone(match, f"No reset link found in email body:\n{body}")
        reset_path = match.group(0).split("example.com", 1)[-1]

        # The reset link opens a valid confirmation form.
        response = self.client.get(reset_path)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["validlink"])
        self.assertIsNotNone(response.context["form"])

        # Submitting a new password updates the credentials.
        response = self.client.post(
            reset_path,
            {
                "new_password1": "BrandNewPassword123!",
                "new_password2": "BrandNewPassword123!",
            },
        )
        self.assertRedirects(response, reverse("accounts:password_reset_complete"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("BrandNewPassword123!"))

    def test_password_reset_link_is_single_use(self):
        self.client.post(reverse("accounts:password_reset"), {"email": self.user.email})
        body = mail.outbox[0].body
        match = re.search(r"https?://[^\s]+/accounts/reset/[^\s]+", body)
        reset_path = match.group(0).split("example.com", 1)[-1]

        self.client.post(
            reset_path,
            {
                "new_password1": "BrandNewPassword123!",
                "new_password2": "BrandNewPassword123!",
            },
        )

        # Replaying the same link must be rejected.
        response = self.client.get(reset_path)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["validlink"])

    def test_invalid_token_shows_invalid_link(self):
        response = self.client.get(
            reverse(
                "accounts:password_reset_confirm",
                kwargs={"uidb64": "invalid", "token": "invalid-token"},
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["validlink"])

    def test_reset_email_has_matching_text_and_html(self):
        self.client.post(reverse("accounts:password_reset"), {"email": self.user.email})
        message = mail.outbox[0]

        self.assertIn("/accounts/reset/", message.body)
        self.assertEqual(len(message.alternatives), 1)
        html_body, mimetype = message.alternatives[0]
        self.assertEqual(mimetype, "text/html")
        self.assertIn("/accounts/reset/", html_body)

    def test_logged_in_user_can_open_reset_link(self):
        # Sign in first: a link requested after login must still open even
        # though the user is currently authenticated.
        self.client.force_login(self.user)
        self.client.post(reverse("accounts:password_reset"), {"email": self.user.email})

        body = mail.outbox[0].body
        match = re.search(r"https?://[^\s]+/accounts/reset/[^\s]+", body)
        reset_path = match.group(0).split("example.com", 1)[-1]

        response = self.client.get(reset_path)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["validlink"])


class PasswordResetFailureTests(TestCase):
    """An SMTP outage must not be reported to the user as a sent email."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="failure@example.com", password="OldPassword123!"
        )

    @override_settings(EMAIL_BACKEND="accounts.tests.FailingEmailBackend")
    def test_send_failure_shows_error_instead_of_done_page(self):
        with self.assertLogs("accounts.forms", level="ERROR"):
            response = self.client.post(
                reverse("accounts:password_reset"), {"email": self.user.email}
            )

        self.assertEqual(response.status_code, 200)
        errors = response.context["form"].non_field_errors().as_text()
        self.assertIn("reset email right now", errors)


class PasswordChangeTests(TestCase):
    """Coverage for changing a password from within Account Settings."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="member@example.com",
            password="OldPassword123!",
            first_name="Test",
            last_name="Member",
        )

    def test_change_password_requires_login(self):
        response = self.client.get(reverse("accounts:password_change"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])

    def test_change_password_updates_password_and_keeps_session(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("accounts:password_change"),
            {
                "old_password": "OldPassword123!",
                "new_password1": "BrandNewPassword123!",
                "new_password2": "BrandNewPassword123!",
            },
        )
        self.assertRedirects(response, reverse("accounts:password_change"))

        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("BrandNewPassword123!"))

        # The user stays signed in after the change.
        response = self.client.get(reverse("accounts:password_change"))
        self.assertEqual(response.status_code, 200)

    def test_change_password_rejects_wrong_current_password(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("accounts:password_change"),
            {
                "old_password": "WrongPassword!",
                "new_password1": "BrandNewPassword123!",
                "new_password2": "BrandNewPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["form"].is_valid())
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("OldPassword123!"))

    def test_account_settings_links_to_password_change(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("dashboard:user-profile"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("accounts:password_change"))

    def test_login_is_case_insensitive_for_email(self):
        User.objects.create_user(
            email="Mixed.Case@Example.com", password="CasePassword123!"
        )
        self.client.post(
            reverse("accounts:login"),
            {"email": "mixed.case@example.com", "password": "CasePassword123!"},
        )
        self.assertIn("_auth_user_id", self.client.session)
