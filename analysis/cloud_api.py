"""Small Cloud.ru Foundation Models client. No redirects, retries or prompt logging."""
import http.client
import json
import re


HOST = "foundation-models.api.cloud.ru"
VERSION = "deepseek-v4.1-flash-1214"


class CloudError(ValueError):
    pass


class ServiceUnavailable(CloudError):
    """Do not submit any more batches during this run."""


class OutputLimit(CloudError):
    """No complete response within the generation budget."""


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise CloudError("В ответе повторяются поля.")
    return result


def _request(key, path, timeout, body=None):
    if not re.fullmatch(r"[!-~]+", key):
        raise CloudError("Проверьте CLOUDRU_API_KEY.")
    conn = http.client.HTTPSConnection(HOST, timeout=timeout)
    try:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        conn.request("GET" if data is None else "POST", path, body=data,
                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            hint = {401: "Проверьте ключ Foundation Models.",
                    403: "Проверьте доступ ключа к моделям проекта.",
                    402: "Проверьте баланс проекта.",
                    429: "Лимит запросов Cloud.ru."}.get(response.status, "")
            raise ServiceUnavailable(f"Cloud.ru {path} — HTTP {response.status}. {hint}")
        raw = response.read(8_000_001)
        if len(raw) > 8_000_000 or key.encode() in raw:
            raise CloudError("Ответ сервиса отклонён.")
        result = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(result, dict):
            raise CloudError("Ожидался объект JSON.")
        return result
    except http.client.HTTPException as error:
        # A partial response may contain the request or untrusted provider output.
        raise ServiceUnavailable("Не удалось получить ответ Cloud.ru.") from error
    finally:
        conn.close()


def select_model(key, timeout=25):
    listing = _request(key, "/v1/models", timeout)
    if not isinstance(listing.get("data"), list):
        raise CloudError("Неверный формат каталога моделей.")
    ids = {x["id"] for x in listing["data"] if isinstance(x, dict)
           and isinstance(x.get("id"), str) and x["id"].split("/")[-1].lower() == VERSION}
    if len(ids) != 1:
        raise CloudError("В каталоге нет однозначного ID DeepSeek V4.1 Flash 1214. "
                         "Генерация не запускалась. Проверьте доступ в Foundation Models.")
    return ids.pop()


def generate(key, model, messages, timeout, usage):
    if model.split("/")[-1].lower() != VERSION:
        raise CloudError("Неожиданная версия модели.")
    data = _request(key, "/v1/chat/completions", timeout, {
        "model": model, "messages": messages, "max_tokens": 8192, "stream": False,
        # Best effort. A gateway can ignore this. The batch limit is independent.
        "reasoning_effort": "none",
    })
    counts = data.get("usage")
    if isinstance(counts, dict):
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if type(counts.get(k)) is int and counts[k] >= 0:
                usage[k] = counts[k]
        details = counts.get("completion_tokens_details")
        if isinstance(details, dict):
            reasoning = details.get("reasoning_tokens")
            if type(reasoning) is int and reasoning >= 0:
                usage["reasoning_tokens"] = reasoning
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise CloudError("Нет однозначного ответа модели.")
    choice = choices[0]
    finish = choice.get("finish_reason")
    if finish == "content_filter":
        raise CloudError("Сервис отказался отвечать (content_filter).")
    if finish == "length":
        raise OutputLimit("Ответ прерван по лимиту длины.")
    message = choice.get("message")
    if finish != "stop" or not isinstance(message, dict) or message.get("refusal"):
        raise CloudError("Нет завершённого ответа модели.")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise CloudError("Модель вернула пустой ответ.")
    return content
