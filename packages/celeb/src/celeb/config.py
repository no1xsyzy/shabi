"""Theatre 配置合并和由 actor 字段显式选用的密钥引用。"""
import os
from pathlib import Path
from typing import Annotated

from dotenv import dotenv_values
from pydantic import BeforeValidator, SecretStr, ValidationInfo


def merge_config(config: dict, patch: dict) -> dict:
    """递归合并表，数组和其他值整体替换，不改动输入。"""
    result = config.copy()
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            value = merge_config(config[key], value)
        result[key] = value
    return result


def read_dotenv(path: Path) -> dict[str, str | None]:
    """只读指定文件，不改写进程环境，也不展开密钥中的美元符号。"""
    return dotenv_values(path, encoding='utf-8-sig', interpolate=False)


def _resolve_secret(value, info: ValidationInfo):
    if not isinstance(value, dict):
        return value
    name = value.get('env')
    if len(value) != 1 or not isinstance(name, str) or not name:
        raise ValueError('密钥引用应为 { env = "变量名" }')
    secret = os.environ.get(name)
    if secret is None:
        dotenv = (info.context or {}).get('dotenv')
        if dotenv is None:
            dotenv = read_dotenv(Path('.env'))
        secret = dotenv.get(name)
    if not secret:
        raise ValueError(f'环境变量 {name} 未设置或为空')
    return SecretStr(secret)


EnvSecret = Annotated[SecretStr, BeforeValidator(_resolve_secret)]
