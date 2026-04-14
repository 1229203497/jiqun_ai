"""ModelAdapter: Agent → LiteLLM → Model 的统一封装层。"""

from __future__ import annotations

import os
import time

import litellm


class ModelAdapter:
    """封装 LiteLLM 调用，返回标准化结果。

    Args:
        merge_system_to_user: 如果为 True，将 system prompt 合并到 user message 中。
            某些代理 API 对长 system prompt 有限制，此选项可解决 502 问题。
    """

    def __init__(
        self,
        model: str = "anthropic/MiniMax-M2.7",
        api_base: str | None = None,
        api_key: str | None = None,
        merge_system_to_user: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ):
        self.model = model
        self.api_base = api_base
        self.api_key = api_key
        self.merge_system_to_user = merge_system_to_user
        self.temperature = temperature
        self.max_tokens = max_tokens

    def call(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        api_base: str | None = None,
        api_key: str | None = None,
        on_token=None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict:
        """调用模型，返回标准化结果。

        Returns:
            {
                "model": str,
                "prompt": str,      # system_prompt 内容
                "output": str,      # 模型输出文本
                "status": str,      # "success" / "error"
                "raw_response": dict,
            }
        """
        # 使用传入参数或实例默认值
        actual_model = model or self.model
        actual_api_base = api_base or self.api_base
        actual_api_key = api_key or self.api_key

        if self.merge_system_to_user:
            # 将 system prompt 合并到 user message，绕过某些 API 的 system 长度限制
            messages = [
                {"role": "system", "content": "你是一个专业助手。"},
                {"role": "user", "content": system_prompt + "\n\n---\n\n" + user_prompt},
            ]
        else:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]

        actual_temperature = temperature if temperature is not None else self.temperature
        actual_max_tokens = max_tokens if max_tokens is not None else self.max_tokens

        kwargs: dict = {"model": actual_model, "messages": messages}
        if actual_api_base:
            kwargs["api_base"] = actual_api_base
        if actual_api_key:
            kwargs["api_key"] = actual_api_key
        if actual_temperature is not None:
            kwargs["temperature"] = actual_temperature
        if actual_max_tokens is not None:
            kwargs["max_tokens"] = actual_max_tokens

        # 带重试的调用（502/503 等瞬时错误自动重试）
        max_retries = 3
        last_error = None
        for attempt in range(max_retries):
            try:
                if on_token is not None:
                    # 流式模式：逐 token 回调
                    stream_resp = litellm.completion(**kwargs, stream=True)
                    output_parts: list[str] = []
                    for chunk in stream_resp:
                        token = (chunk.choices[0].delta.content or "") if chunk.choices else ""
                        if token:
                            output_parts.append(token)
                            on_token(token)
                    output = "".join(output_parts)
                    return {
                        "model": actual_model,
                        "prompt": system_prompt,
                        "output": output,
                        "status": "success",
                        "raw_response": {"streamed": True},
                    }
                else:
                    response = litellm.completion(**kwargs)
                    output = response.choices[0].message.content or ""
                    return {
                        "model": actual_model,
                        "prompt": system_prompt,
                        "output": output,
                        "status": "success",
                        "raw_response": response.model_dump(),
                    }
            except Exception as e:
                last_error = e
                err_str = str(e).lower()
                # 仅对 502/503/超时 等瞬时错误重试
                is_retryable = any(k in err_str for k in [
                    "502", "503", "badgateway", "upstream", "timeout", "connection",
                ])
                if is_retryable and attempt < max_retries - 1:
                    wait = (attempt + 1) * 5  # 5s, 10s
                    time.sleep(wait)
                    continue
                break

        return {
            "model": actual_model,
            "prompt": system_prompt,
            "output": f"[ERROR] model={actual_model}, error={last_error!s}",
            "status": "error",
            "raw_response": {"error": str(last_error)},
        }
