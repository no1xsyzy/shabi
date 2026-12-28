"""两个运行入口共用的 Sentry 初始化和请求密钥脱敏。"""
from urllib.parse import quote

from pydantic import SecretStr


class _RedactSecrets:
    """在 SDK 序列化之后处理事件，覆盖 URL、面包屑、调用栈局部变量和事务。"""

    def __init__(self, secrets: set[SecretStr], callback):
        self.secrets = secrets
        self.callback = callback

    def __call__(self, event, hint):
        if self.callback is not None:
            event = self.callback(event, hint)
        if not self.secrets or event is None:
            return event
        values = {secret.get_secret_value() for secret in self.secrets.copy()}
        patterns = sorted(values | {quote(v, safe='') for v in values}, key=len, reverse=True)

        def redact(value):
            if isinstance(value, str):
                for pattern in patterns:
                    value = value.replace(pattern, '[Filtered]')
            elif isinstance(value, dict):
                return {key: redact(item) for key, item in value.items()}
            elif isinstance(value, list):
                return [redact(item) for item in value]
            return value

        return redact(event)


def init_sentry(options: dict):
    import sentry_sdk
    from sentry_sdk.integrations.asyncio import AsyncioIntegration

    # 密钥随客户端释放。请求所属事务可能在请求完成后才上报。
    secrets = set()
    options = options.copy()
    for hook in ('before_send', 'before_send_transaction'):
        options[hook] = _RedactSecrets(secrets, options.get(hook))
    sentry_sdk.init(**options, integrations=[AsyncioIntegration()])


def request_secret(secret: SecretStr) -> str:
    """仅在发请求前解开密钥，同时让本次运行的 Sentry 客户端识别它。"""
    import sentry_sdk

    if secret and sentry_sdk.is_initialized():
        hook = sentry_sdk.get_client().options.get('before_send')
        if isinstance(hook, _RedactSecrets):
            hook.secrets.add(secret)
    return secret.get_secret_value()
