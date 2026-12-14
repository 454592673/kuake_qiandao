import io
import json
import os
import smtplib
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import httpx

import main

ENV = {"QUARK_KPS": "test-kps", "QUARK_SIGN": "test-sign", "QUARK_VCODE": "test-vcode"}
MAIL = {"EMAIL": "test@example.invalid", "PASSWORD": "dummy", "SMTP_SERVER": "smtp.invalid"}
SIGNED = {"code": 0, "data": {"cap_sign": {"sign_daily": True, "sign_daily_reward": 20971520}}}
UNSIGNED = {"code": 0, "data": {"cap_sign": {"sign_daily": False}}}


class CheckinTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV, clear=True))
        self.sleep = self.enterContext(patch("main.time.sleep"))
        self.mail = self.enterContext(patch("main.send_email"))

    def run_script(self, *replies):
        calls = []
        queue = iter(replies)

        def respond(request):
            calls.append(request.method)
            self.assertEqual(request.url.params["kps"], ENV["QUARK_KPS"])
            if request.method == "POST":
                self.assertTrue(request.url.path.endswith("/sign"))
                self.assertEqual(json.loads(request.content), {"sign_cyclic": True})
            else:
                self.assertTrue(request.url.path.endswith("/info"))
            value = next(queue)
            if isinstance(value, Exception):
                raise value
            if isinstance(value, int):
                return httpx.Response(value)
            if isinstance(value, bytes):
                return httpx.Response(200, content=value)
            return httpx.Response(200, json=value)

        client = httpx.Client(
            base_url=main.BASE_URL,
            params=main.quark_params(),
            transport=httpx.MockTransport(respond),
        )
        with patch("main.httpx.Client", return_value=client):
            result = main.main()
        return result, calls

    def test_empty_secret(self):
        os.environ["QUARK_KPS"] = " "
        with patch("main.httpx.Client") as client:
            self.assertEqual(main.main(), 1)
            client.assert_not_called()

    def test_already_signed(self):
        self.assertEqual(self.run_script(SIGNED), (0, ["GET"]))
        self.mail.assert_not_called()

    def test_manual_notification(self):
        os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        self.assertEqual(self.run_script(SIGNED), (0, ["GET"]))
        self.mail.assert_called_once()

    def test_checkin_verified(self):
        self.assertEqual(
            self.run_script(UNSIGNED, {"code": 0}, SIGNED), (0, ["GET", "POST", "GET"])
        )
        self.assertIn("20.00 MB", self.mail.call_args.args[0])

    def test_ambiguous_post_is_verified_without_duplicate(self):
        for response in ({}, b"<html>", 409, 503, httpx.ReadTimeout("timeout"), {"code": 7}):
            with self.subTest(response=response):
                self.assertEqual(
                    self.run_script(UNSIGNED, response, SIGNED), (0, ["GET", "POST", "GET"])
                )

    def test_malformed_info_fails_closed(self):
        for response in ({}, b"<html>", [], {"code": 0, "data": {"cap_sign": {"sign_daily": "0"}}}):
            with self.subTest(response=response):
                self.assertEqual(self.run_script(*([response] * 4)), (1, ["GET"] * 4))
        self.mail.assert_not_called()

    def test_auth_and_business_errors(self):
        for response in (401, 403, {"code": 123, "message": "private"}):
            self.assertEqual(self.run_script(response), (1, ["GET"]))
            self.assertEqual(
                self.run_script(UNSIGNED, response, UNSIGNED), (1, ["GET", "POST", "GET"])
            )
        self.mail.assert_not_called()

    def test_positive_post_without_confirmation_fails(self):
        self.assertEqual(
            self.run_script(*([UNSIGNED, {"code": 0}, UNSIGNED] * 4)),
            (1, ["GET", "POST", "GET"] * 4),
        )
        self.assertEqual(self.sleep.call_count, 3)
        self.mail.assert_not_called()

    def test_delayed_confirmation(self):
        self.assertEqual(
            self.run_script(UNSIGNED, {}, UNSIGNED, SIGNED), (0, ["GET", "POST", "GET", "GET"])
        )
        self.mail.assert_called_once()

    def test_transient_failure_retry(self):
        self.assertEqual(
            self.run_script(503, 429, httpx.ReadTimeout("timeout"), SIGNED), (0, ["GET"] * 4)
        )
        self.assertEqual(self.sleep.call_count, 3)


class EmailTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, dict(MAIL, SMTP_PORT="587", MAIL_PROVIDER="")))
        self.smtp = self.enterContext(patch("main.smtplib.SMTP"))
        self.secure = self.enterContext(patch("main.smtplib.SMTP_SSL"))
        self.secure.return_value.esmtp_features = {"auth": " LOGIN PLAIN XOAUTH XOAUTH2 LOGIN"}

    def test_qq_uses_fixed_tls_endpoint(self):
        os.environ.update(MAIL_PROVIDER="qq", EMAIL="test@qq.com")
        main.send_email("test")
        self.smtp.assert_not_called()
        self.assertEqual(self.secure.call_args.args, ("smtp.qq.com", 465))
        server = self.secure.return_value
        server.ehlo_or_helo_if_needed.assert_called_once()
        server.login.assert_not_called()
        server.auth.assert_called_once_with("LOGIN", server.auth_login, initial_response_ok=False)
        server.send_message.assert_called_once()
        server.close.assert_called_once()

    def test_qq_refuses_mismatched_credentials(self):
        os.environ["MAIL_PROVIDER"] = "qq"
        for address in ("test@example.invalid", "bad@x@qq.com", "@qq.com", "test@qq.com.invalid"):
            os.environ["EMAIL"] = address
            with redirect_stdout(io.StringIO()) as out:
                main.send_email("test")
            self.assertIn("::warning", out.getvalue())
            self.assertNotIn(address, out.getvalue())
        self.smtp.assert_not_called()
        self.secure.assert_not_called()

    def test_qq_disconnect_during_login(self):
        os.environ.update(MAIL_PROVIDER="qq", EMAIL="test@qq.com")
        server = self.secure.return_value
        server.auth.side_effect = smtplib.SMTPServerDisconnected("dummy")
        with redirect_stdout(io.StringIO()) as out:
            main.send_email("test")
        self.assertIn("登录失败 (SMTPServerDisconnected)", out.getvalue())
        self.assertNotIn("dummy", out.getvalue())
        server.send_message.assert_not_called()
        server.close.assert_called_once()

    def test_qq_auth_failure_is_not_retried_or_exposed(self):
        os.environ.update(MAIL_PROVIDER="qq", EMAIL="test@qq.com")
        server = self.secure.return_value
        server.auth.side_effect = smtplib.SMTPAuthenticationError(
            502, b"Invalid input from test@qq.com"
        )
        with redirect_stdout(io.StringIO()) as out:
            main.send_email("test")
        self.assertIn("LOGIN 登录失败 (SMTP 502)", out.getvalue())
        self.assertIn("拒绝了登录输入", out.getvalue())
        self.assertNotIn("test@qq.com", out.getvalue())
        server.auth.assert_called_once()
        server.login.assert_not_called()
        server.send_message.assert_not_called()
        server.close.assert_called_once()

    def test_qq_without_login_uses_negotiation(self):
        os.environ.update(MAIL_PROVIDER="qq", EMAIL="test@qq.com")
        server = self.secure.return_value
        server.esmtp_features = {"auth": " PLAIN"}
        main.send_email("test")
        server.auth.assert_not_called()
        server.login.assert_called_once_with("test@qq.com", "dummy")
        server.send_message.assert_called_once()

    def test_ssl(self):
        os.environ["SMTP_PORT"] = "465"
        main.send_email("test")
        self.smtp.assert_not_called()
        self.secure.return_value.starttls.assert_not_called()
        self.secure.return_value.send_message.assert_called_once()

    def test_starttls(self):
        os.environ["SMTP_PORT"] = ""
        main.send_email("test")
        self.assertEqual(self.smtp.call_args.args[1], 587)
        self.smtp.return_value.starttls.assert_called_once()
        self.smtp.return_value.send_message.assert_called_once()
        self.secure.assert_not_called()

    def test_no_mail(self):
        with patch.dict(os.environ, {}, clear=True):
            main.send_email("test")
        self.smtp.assert_not_called()
        self.secure.assert_not_called()

    def test_warning_is_redacted(self):
        self.smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"dummy")
        with redirect_stdout(io.StringIO()) as out:
            main.send_email("test")
        self.assertIn("::warning", out.getvalue())
        self.assertIn("535", out.getvalue())
        self.assertNotIn("dummy", out.getvalue())
        self.smtp.return_value.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
