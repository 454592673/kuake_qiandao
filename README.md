# 夸克自动签到
该仓库是对下面开源项目的精简版本，主要功能是自动签到，并通知到邮箱。
## 参考开源项目

[Auto_Check_In](https://github.com/BNDou/Auto_Check_In/blob/main/checkIn_Quark.py)

## 配置

抓包流程：
【手机端】

1. 打开[reqable](https://reqable.com/zh-CN/)抓包工具，手机端访问签到页
2. 搜索找到域名 https://drive-m.quark.cn 的请求信息
   ![抓包](docs/抓包.jpg)
3. 复制url后面的参数: kps sign vcode并设置到环境变量中
   ![参数](docs/复制.png)
6666
## 配置环境变量

### 必要配置

|    抓包的参数    |      说明      |
|:-----------:|:------------:|
|  QUARK_KPS  | 抓包参数的kps_wg  |
| QUARK_SIGN  | 抓包参数的sign_wg |
| QUARK_VCODE |  抓包参数的vcode  |

### 可选配置

> qq邮箱可访问网页的，然后点击头像，进入账号与安全，如图获取授权码即密码
> 服务器：smtp.qq.com 端口：587
> **其他邮箱自行搜索**
![邮箱](docs/邮箱配置.png)

|   邮件通知配置    |    说明     |
|:-----------:|:---------:|
| SMTP_SERVER | smtp服务器地址 |
|  SMTP_PORT  | 465 使用 SSL，587 使用 STARTTLS，留空默认 587   |
|    EMAIL    |  接收通知的邮箱  |
|  PASSWORD   |  邮箱的授权码   |

## Github Actions自动签到配置

![img.png](docs/secrets.png)

### 运行与排错

- 计划在北京时间每天 01:23、10:05、17:37 运行。GitHub 可能延迟执行，每次按实际运行时的签到状态判断。
- 每轮先查状态，未签到才提交，再查询确认。网络异常、服务端临时错误、响应异常或签到尚未确认时，依次等待 5、15、45 秒，最多重试三次。最终无法确认会以非零状态退出。
- 邮件为可选项。定时任务发现当天已签到时跳过通知。通过 Actions 页面的 Run workflow 手动运行，即使已签到也会尝试发送已配置的通知。邮件失败会单独显示警告，包含出错阶段，签到结果不受影响。
- 本地运行 `uv run python -m unittest` 可执行离线测试，无需配置账号。
