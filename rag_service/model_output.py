"""Parse and retry structured chat model output."""
import json
import re

from .common import DemoError


class ModelOutputError(ValueError):
    pass


class ModelRequestError(ValueError):
    pass


def parse_object(message):
    if not isinstance(message, dict) or message.get('tool_calls') or not isinstance(message.get('content'), str):
        raise ModelOutputError('模型没有返回 JSON 文本')
    content = message['content'].strip().removeprefix('\ufeff').strip()
    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', content, re.DOTALL | re.IGNORECASE)
    if fenced:
        content = fenced[1]
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        raise ModelOutputError('模型返回的 JSON 格式无效') from None
    if not isinstance(data, dict):
        raise ModelOutputError('模型返回的 JSON 必须是对象')
    return data


def complete_object(model, prompt, validate, stage):
    instruction, *messages = prompt
    for attempt in range(2):
        try:
            response = model.complete([instruction, *messages])
        except TimeoutError:
            raise ModelRequestError(f'{stage}失败：模型请求超时，请重试。') from None
        except DemoError as error:
            raise ModelRequestError(f'{stage}失败：{error}') from None
        try:
            return validate(parse_object(response))
        except ModelOutputError as error:
            if attempt:
                raise ModelOutputError(f'{stage}失败：{error}。') from None
            instruction = {**instruction, 'content': instruction['content'] +
                           f'\n上一次输出未通过校验：{error}。请纠正后重新生成，只返回符合要求的 JSON。'}
