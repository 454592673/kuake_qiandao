import os
import smtplib
import ssl
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import httpx
from loguru import logger

BASE_URL = "https://drive-m.quark.cn/1/clouddrive/capacity/growth/"
BACKOFF = (5, 15, 45)
CHINA = timezone(timedelta(hours=8))


class CheckinError(Exception):
    """只包含可公开记录的错误，不携带 URL、响应正文或凭据。"""


class RetryableError(CheckinError):
    pass


def quark_params():
    params = {"pr": "ucpro", "fr": "android"}
    for key in ("kps", "sign", "vcode"):
        name = "QUARK_" + key.upper()
        value = os.getenv(name, "").strip()
        if not value:
            raise CheckinError(f"缺少配置 {name}")
        params[key] = value
    return params


def request(client, endpoint):
    try:
        if endpoint == "sign":
            response = client.post("sign", json={"sign_cyclic": True})
        else:
            response = client.get("info")
    except httpx.HTTPError as exc:
        raise RetryableError(f"{endpoint} 请求异常 ({type(exc).__name__})") from None

    status = response.status_code
    if status != 200:
        temporary = status in (408, 425, 429) or status >= 500
        error = RetryableError if temporary else CheckinError
        raise error(f"{endpoint} HTTP {status}")
    try:
        result = response.json()
    except ValueError:
        raise RetryableError(f"{endpoint} HTTP 200，响应不是有效 JSON") from None
    if not isinstance(result, dict) or type(result.get("code")) is not int:
        raise RetryableError(f"{endpoint} HTTP 200，code 缺失或类型异常")
    if result["code"] != 0:
        raise CheckinError(f"{endpoint} 业务错误 code={result['code']}")
    return result.get("data")


def user_info(client):
    data = request(client, "info")
    sign = data.get("cap_sign") if isinstance(data, dict) else None
    daily = sign.get("sign_daily") if isinstance(sign, dict) else None
    if type(daily) not in (bool, int) or daily not in (0, 1):
        raise RetryableError("info 响应的 cap_sign.sign_daily 缺失或类型异常")
    return data


def checkin(client):
    # 每轮先查状态。POST 超时、响应异常或并发签到时，以查询结果为准。
    attempted = False
    for delay in (*BACKOFF, None):
        try:
            data = user_info(client)
            if data["cap_sign"]["sign_daily"]:
                return data, attempted
            attempted = True
            sign_error = None
            try:
                request(client, "sign")
            except CheckinError as exc:
                sign_error = exc
                logger.warning("签到请求异常，正在复查状态：{}", exc)
            data = user_info(client)
            if data["cap_sign"]["sign_daily"]:
                return data, True
            if sign_error:
                raise sign_error
            raise RetryableError("签到后复查仍显示今日未签到")
        except RetryableError as exc:
            if delay is None:
                raise
            logger.warning("{}，{} 秒后重新查询", exc, delay)
            time.sleep(delay)


def human_unit(size):
    if type(size) not in (int, float) or not 0 <= size <= 2**64:
        return "未知"
    size /= 1024**2
    for unit in ("MB", "GB", "TB", "PB"):
        if size < 1024 or unit == "PB":
            return f"{size:.2f} {unit}"
        size /= 1024


def notification(data):
    sign = data["cap_sign"]
    lines = [
        f"今日已签到，获得容量：{human_unit(sign.get('sign_daily_reward'))}，"
        f"签到进度：{sign.get('sign_progress', '未知')}"
    ]
    expires = data.get("super_vip_exp_at")
    expiry = "未知"
    if type(expires) is int and 0 < expires < 253402272000000:
        expiry = datetime.fromtimestamp(expires / 1000, CHINA).strftime("%Y-%m-%d %H:%M:%S")
    total, used = data.get("total_capacity"), data.get("use_capacity")
    lines.append(f"会员类型：{data.get('member_type', '未知')}，过期时间：{expiry}")
    lines.append(f"总计容量：{human_unit(total)}，使用容量：{human_unit(used)}")
    if type(total) is int and type(used) is int and 0 <= used <= total and total > 0:
        lines.append(f"使用百分比：{used / total:.2%}")
    return "\n".join(lines)


def send_email(body):
    host, port, email, password = (
        os.getenv(key, "").strip() for key in ("SMTP_SERVER", "SMTP_PORT", "EMAIL", "PASSWORD")
    )
    qq = os.getenv("MAIL_PROVIDER", "").strip().lower() == "qq"
    if qq:
        if not email and not password:
            logger.info("未配置邮件通知，跳过")
            return
        # 不把其他服务商的账号和凭据提交给 QQ 邮箱。
        local, _, domain = email.partition("@")
        if not local or domain.lower() != "qq.com" or not password:
            print(
                "::warning title=签到已确认，邮件通知未发送::请核对 EMAIL 和 PASSWORD 是否为完整 QQ 邮箱地址及 SMTP 授权码"
            )
            return
        host, port = "smtp.qq.com", "465"
    elif not any((host, port, email, password)):
        logger.info("未配置邮件通知，跳过")
        return
    stage = "检查配置"
    try:
        if not all((host, email, password)):
            raise ValueError()
        port = int(port or "587")
        if not 1 <= port <= 65535:
            raise ValueError()
        msg = EmailMessage()
        msg["From"] = msg["To"] = email
        msg["Subject"] = "夸克网盘自动签到"
        msg.set_content(body)
        context = ssl.create_default_context()
        stage = "连接服务器"
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=20, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=20)
        try:
            if port != 465:
                stage = "STARTTLS"
                server.starttls(context=context)
            if qq:
                stage = "SMTP 握手"
                server.ehlo_or_helo_if_needed()
            stage = "登录"
            if qq and "LOGIN" in server.esmtp_features.get("auth", "").upper().split():
                # QQ 支持 LOGIN 时直接使用它。login() 会先试 PLAIN，并可能覆盖首次失败原因。
                stage = "LOGIN 登录"
                server.user, server.password = email, password
                server.auth("LOGIN", server.auth_login, initial_response_ok=False)
            else:
                server.login(email, password)
            stage = "提交邮件"
            server.send_message(msg)
        finally:
            server.close()
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        code = getattr(exc, "smtp_code", None)
        detail = f"SMTP {code}" if type(code) is int else type(exc).__name__
        hint = ""
        if qq and stage.endswith("登录"):
            # 服务端原文可能含账号或 IP，日志只给出预定义的分类。
            reply = getattr(exc, "smtp_error", b"")
            reply = reply.lower() if isinstance(reply, bytes) else b""
            if b"invalid input" in reply:
                hint = "，服务器拒绝了登录输入"
            elif b"not implemented" in reply or b"not supported" in reply:
                hint = "，服务器不支持此认证命令"
            elif code == 535:
                hint = "，请核对 SMTP 服务、邮箱账号和授权码"
            elif code == 502:
                hint = "，服务器拒绝了认证命令，请查看 QQ 邮箱登录安全提醒"
        print(f"::warning title=签到已确认，邮件通知失败::{stage}失败 ({detail}){hint}")
        return
    logger.info("邮件已提交给 SMTP 服务器")


def main():
    try:
        with httpx.Client(base_url=BASE_URL, params=quark_params(), timeout=15) as client:
            data, attempted = checkin(client)
    except CheckinError as exc:
        logger.error("未能确认今日签到：{}", exc)
        return 1

    if attempted or os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
        logger.success(
            "已确认今日签到，获得容量：{}", human_unit(data["cap_sign"].get("sign_daily_reward"))
        )
        send_email(notification(data))
    else:
        logger.info("今日已签到，跳过重复签到和通知")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
