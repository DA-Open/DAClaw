"""Encrypted, actor-bound credentials and restricted OpenAI-compatible transport."""

import asyncio
import base64
import binascii
import hmac
import ipaddress
import json
import os
import re
import socket
from dataclasses import dataclass

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from openai.types.chat import ChatCompletion

from ...contracts import InvalidRequest, InvalidTransition, NotFound, new_id
from ..model_measurement import CallObservation, observe_personal
from .base import ModelError, http_failure, reported_usage
from .config import ModelConfig, WireProtocol
from .openai_chat import OpenAIChatAdapter


_PROXY_DNS_POOL = ipaddress.ip_network("198.18.0.0/15")
_EVALUATION_REVISION_KEY = os.urandom(32)
_PUBLIC_DNS_URL = "https://1.1.1.1/dns-query"
_MODEL_ID_ERRORS = ("model_not_found", "invalid_model", "model_not_supported", "unsupported_model")


class _ResponseTooLarge(ValueError):
    pass


async def _response_json(response: httpx.Response, *, limit: int):
    body = bytearray()
    async for part in response.aiter_bytes():
        if len(body) + len(part) > limit:
            raise _ResponseTooLarge
        body.extend(part)
    return json.loads(body)


def model_base(value: str, test_endpoint: str | None = None) -> httpx.URL:
    try:
        url = httpx.URL(value.strip().rstrip("/"))
    except (httpx.InvalidURL, ValueError):
        raise InvalidRequest("模型服务地址无效。") from None
    if (not url.host or url.userinfo or url.query or url.fragment
            or not re.fullmatch(rb"(?:/[a-zA-Z0-9_~-][a-zA-Z0-9_.~-]*)*/?", url.raw_path)):
        raise InvalidRequest("请填写无凭据、查询参数或片段的模型服务基础 URL。")
    if str(url) == test_endpoint and url.scheme == "http" and url.host == "127.0.0.1" and url.port:
        return url
    if url.scheme != "https" or url.port not in (None, 443):
        raise InvalidRequest("模型服务必须使用公网 HTTPS 标准端口。")
    return url


def public_ip(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and (
        address.ipv4_mapped or address.sixtofour or address.teredo or
        address not in ipaddress.IPv6Network("2000::/3")
    ):
        return False
    return address.is_global and not address.is_multicast and not address.is_reserved


async def resolve_address(url: httpx.URL) -> str:
    try:
        async with asyncio.timeout(4):
            rows = await asyncio.get_running_loop().getaddrinfo(url.host, 443, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(row[4][0] for row in rows))
        if addresses and all(public_ip(address) for address in addresses):
            return next((address for address in addresses if ":" not in address), addresses[0])
        trusted_hosts = {v.strip().lower() for v in os.getenv("DARAOS_HARNESS_MODEL_PUBLIC_DNS_HOSTS", "").split(",") if v.strip()}
        if (url.host in trusted_hosts and addresses and not re.fullmatch(r"[\d.]+", url.host)
                and all(ipaddress.ip_address(addr) in _PROXY_DNS_POOL for addr in addresses)):
            # On fake-IP networks resolve the explicitly configured public name independently.
            # Only the hostname goes to the resolver. The model request still uses pinned IP and original TLS SNI.
            return await public_dns_address(url.host)
    except (TimeoutError, OSError, ValueError):
        raise InvalidRequest("无法解析模型服务的公网地址。") from None
    raise InvalidRequest("模型地址解析到了非公网网络。")


async def public_dns_address(host: str) -> str:
    async def lookup(client, record, number):
        async with client.stream("GET", _PUBLIC_DNS_URL, params={"name": host, "type": record},
                                 headers={"accept": "application/dns-json"}) as response:
            response.raise_for_status()
            answer = await _response_json(response, limit=65536)
        if answer["Status"] != 0 or answer.get("TC"):
            raise ValueError("incomplete DNS answer")
        values = [row["data"] for row in answer.get("Answer", []) if row["type"] == number]
        if not all(isinstance(value, str) for value in values):
            raise ValueError("invalid DNS address")
        return values

    try:
        async with asyncio.timeout(6), httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5) as client:
            v4, v6 = await asyncio.gather(lookup(client, "A", 1), lookup(client, "AAAA", 28))
        addresses = v4 + v6
        if addresses and all(public_ip(ip) for ip in addresses):
            return addresses[0]
    except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    raise InvalidRequest("未取得可验证的公网地址，请检查该服务商的 DNS 配置。")


class _ModelTransport(httpx.AsyncHTTPTransport):
    """Connect to the checked IP while keeping original TLS and HTTP names."""

    def __init__(
        self, endpoint: httpx.URL, test: bool, method: str = "POST", *, observation: CallObservation | None = None,
    ):
        super().__init__(trust_env=False)
        self.endpoint = endpoint
        self.test = test
        self.method = method
        self.observation = observation

    async def handle_async_request(self, request):
        if request.method != self.method or request.url != self.endpoint:
            raise ModelError("模型请求目标与保存的地址不符。", retryable=False)
        destination = request.url
        if not self.test:
            hostname = request.url.host
            address = await resolve_address(request.url)
            request.extensions["sni_hostname"] = hostname
            destination = request.url.copy_with(host=address)
        if self.observation is not None:
            self.observation.dispatch(request)
        request.url = destination
        response = await super().handle_async_request(request)
        if self.observation is not None:
            self.observation.headers(request, response)
        return response


async def _provider_error(
    response: httpx.Response, *, listing: bool = False, observation: CallObservation | None = None,
) -> ModelError:
    status = response.status_code
    # A bill or quota code can accompany any error status. Never forward
    # provider text to the user, and never reread the response stream.
    try:
        payload = await _response_json(response, limit=16384)
    except json.JSONDecodeError as exc:
        payload = {} if not exc.doc.strip() else None
    except (ValueError, RecursionError, httpx.HTTPError, httpx.StreamError, TimeoutError) as exc:
        payload = None
        if observation is not None and isinstance(exc, (httpx.HTTPError, httpx.StreamError, TimeoutError)):
            observation.personal_failure(
                "timeout" if isinstance(exc, (httpx.TimeoutException, TimeoutError)) else "http_error"
            )
    if status == 401:
        message = "服务商未接受 API 密钥（HTTP 401）。请检查密钥与服务地址。"
    elif status == 403:
        message = "服务商拒绝访问（HTTP 403）。请检查此密钥的权限和可用模型。"
    elif 300 <= status < 400:
        message = "服务商要求重定向。请直接填写兼容 OpenAI 的 HTTPS 基础 URL。"
    elif listing:
        message = f"服务商无法返回可用模型（HTTP {status}）。也可手动填写模型名称。"
    elif status == 429:
        message = "服务商请求受限（HTTP 429）。请检查额度或稍后再试。"
    elif status in (400, 404, 422):
        error = payload.get("error") if isinstance(payload, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if code in _MODEL_ID_ERRORS:
            message = "服务商未找到或未开放该模型。请核对 API 模型 ID，或读取可用模型后选择。"
        elif status == 404:
            message = "服务商未找到对话接口（HTTP 404）。请检查基础 URL 和 API 模型 ID。"
        else:
            message = f"服务商拒绝对话请求（HTTP {status}）。请检查 API 模型 ID 和接口兼容性。"
    else:
        message = f"个人模型返回 HTTP {status}。"
    failure = http_failure(WireProtocol.OPENAI_CHAT, status, message, payload)
    if not isinstance(payload, dict):
        # An unreadable or truncated bill cannot establish an unbilled refusal.
        failure.details["usage_missing"] = True
    return failure


class PersonalModel(OpenAIChatAdapter):
    def __init__(self, data: dict, test_endpoint: str | None):
        base = model_base(data["base_url"], test_endpoint)
        limit_field = "max_completion_tokens" if base.host == "api.openai.com" else "max_tokens"
        super().__init__(ModelConfig(provider="custom", base_url=str(base), model=data["model"],
                                     max_tokens_param=limit_field, max_output_tokens=2048), client=self)
        self.endpoint = httpx.URL(str(base).rstrip("/") + "/chat/completions")
        self._key = data["api_key"]
        self._test = str(base) == test_endpoint and base.scheme == "http"

    async def _complete(self, payload: dict, *, observation: CallObservation | None = None) -> ChatCompletion:
        receipt = None
        try:
            transport = _ModelTransport(self.endpoint, self._test, observation=observation)
            headers = {"Authorization": "Bearer " + self._key}
            async with (asyncio.timeout(40), httpx.AsyncClient(transport=transport, trust_env=False,
                                                              follow_redirects=False, timeout=25) as client):
                async with client.stream("POST", self.endpoint, json=payload, headers=headers) as response:
                    if response.status_code != 200:
                        raise await _provider_error(response, observation=observation)
                    parsed = await _response_json(response, limit=1024 * 1024)
            if json.dumps(self._key)[1:-1] in json.dumps(parsed):
                raise ModelError("个人模型返回了敏感内容，已拒绝保存该回复。", retryable=False, responded=True, usage_missing=True)
            # Validate the raw bill before ChatCompletion coerces numeric strings.
            # Invalid usage must not suppress otherwise valid text or tool calls.
            if not isinstance(parsed, dict):
                raise ValueError("invalid completion")
            receipt = parsed  # Keep the checked body intact if choices fail SDK validation.
            raw_usage = parsed.get("usage")
            if observation is not None:
                observation.personal_usage(raw_usage if isinstance(raw_usage, dict) else None, response)
            bill = reported_usage(self.protocol, raw_usage)
            if bill is None:
                parsed = {**parsed, "usage": None}
            try:
                completion = ChatCompletion.model_validate(parsed)
            except ValueError:
                # The SDK also requires a total and validates optional detail objects.
                # A malformed detail cannot invalidate the primary counters or answer.
                if bill is None:
                    raise
                counters = dict(prompt_tokens=bill.input_tokens, completion_tokens=bill.output_tokens,
                                total_tokens=bill.total_tokens)
                completion = ChatCompletion.model_validate({**parsed, "usage": counters})
            return completion
        except ModelError:
            raise
        except InvalidRequest as exc:
            raise ModelError(exc.message, retryable=False) from None
        except _ResponseTooLarge:
            raise ModelError("个人模型响应过大。", retryable=False, responded=True, usage_missing=True) from None
        except (httpx.HTTPError, TimeoutError) as exc:
            if observation is not None:
                observation.personal_failure(
                    "timeout" if isinstance(exc, (httpx.TimeoutException, TimeoutError)) else "http_error"
                )
            raise ModelError("无法连接个人模型服务。", retryable=True, responded=False) from None
        except (ValueError, TypeError, RecursionError):
            raise http_failure(self.protocol, 200, "个人模型返回内容不符合 Chat Completions 格式。", receipt) from None
        finally:
            if observation is not None:
                observation.personal_finished()

    async def next_step(self, context, *, max_output_tokens=None):
        request, names = self._prepare(context, max_output_tokens)
        try:
            response = await self._complete(request, observation=observe_personal())
            return self.parse_response(response, request=request, names=names)
        except ModelError:
            raise
        except Exception:  # Provider response data must not escape into retry, trace or log messages.
            raise ModelError("个人模型无法生成有效的对话结果。", retryable=False, responded=True, usage_missing=True) from None

    async def complete_text(self, system: str, user: str, *, max_output_tokens: int = 640) -> str:
        if not 1 <= max_output_tokens <= 1024:
            raise ValueError("scheduled model output budget must be between 1 and 1024 tokens")
        response = await self._complete({
            "model": self.model, self.config.max_tokens_param: max_output_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        })
        text = response.choices[0].message.content if response.choices else None
        if not isinstance(text, str) or not text.strip() or len(text) > 8192:
            raise ModelError("个人模型没有返回有效文本。", retryable=False, responded=True)
        return text.strip()

    async def check(self) -> None:
        response = await self._complete({"model": self.model, self.config.max_tokens_param: 24,
                                         "messages": [{"role": "user", "content": "Reply with OK."}]})
        if not response.choices or not response.choices[0].message.content:
            raise ModelError("个人模型没有返回文本。", retryable=False, responded=True)


@dataclass
class _Profiles:
    active_id: str | None
    items: dict[str, dict[str, str]]

    def selected(self):
        return self.items.get(self.active_id)

    def get(self, profile_id: str) -> dict[str, str]:
        if profile_id not in self.items:
            raise NotFound("未找到这项模型配置。")
        return self.items[profile_id]


class PersonalModels:
    def __init__(self, store, key: str, test_endpoint: str | None = None):
        try:
            raw = base64.b64decode(key, altchars=b"-_", validate=True)
            if len(raw) != 32:
                raise ValueError()
            self.cipher = AESGCM(raw)
        except (ValueError, binascii.Error):
            raise RuntimeError("DARAOS_HARNESS_ACTOR_MODEL_KEY must be a base64-encoded 32-byte key") from None
        self.store = store
        self.test_endpoint = str(model_base(test_endpoint, test_endpoint)) if test_endpoint else None

    @staticmethod
    def _owner(actor) -> bytes:
        return json.dumps(["dara-model-v1", actor.scope_id, actor.actor_id]).encode()

    def _open(self, actor, envelope) -> _Profiles | None:
        if not envelope:
            return None
        try:
            data = json.loads(self.cipher.decrypt(envelope[:12], envelope[12:], self._owner(actor)))
            if not isinstance(data, dict):
                raise ValueError
            if "version" not in data:
                state = _Profiles("legacy", {"legacy": {"name": "原有配置", **data}})
            elif data["version"] == 2 and isinstance(data.get("items"), dict) and "active_id" in data:
                state = _Profiles(data["active_id"], data["items"])
            else:
                raise ValueError
            if state.active_id is not None and state.active_id not in state.items:
                raise ValueError
            if any(not isinstance(item, dict) or not all(isinstance(item.get(field), str)
                   for field in ("name", "base_url", "model", "api_key")) for item in state.items.values()):
                raise ValueError
            return state
        except (InvalidTag, ValueError, TypeError):
            raise InvalidTransition("无法解密个人模型配置，请清除并重新保存。") from None

    @staticmethod
    def view(data):
        return {"configured": bool(data), "base_url": data["base_url"] if data else "",
                "model": data["model"] if data else "", "api_key_mask": "••••••••" if data else None}

    @staticmethod
    def _collection(state: _Profiles | None):
        items = [
            {"id": profile_id, "name": row["name"], "base_url": row["base_url"],
             "model": row["model"], "api_key_mask": "••••••••"}
            for profile_id, row in (state.items.items() if state else ())
        ]
        active_id = state.active_id if state else None
        return {"enabled": True, "active_id": active_id,
                "selection_required": state is not None and active_id is None, "items": items}

    async def profiles(self, actor):
        return self._collection(await self._state(actor))

    async def evaluation(self, actor, profile_id, *, revision=None, effort="low", payload=None):
        """Pin one private profile without exporting the provider credential to a solver."""
        data = self._require_profile(await self._state(actor), profile_id)
        binding = json.dumps([actor.scope_id, actor.actor_id, profile_id, data], sort_keys=True).encode()
        current = hmac.digest(_EVALUATION_REVISION_KEY, binding, "sha256").hex()
        if revision is not None and revision != current:
            raise InvalidTransition("评测配置已变更，请重新确认。")
        if payload is None:
            base = model_base(data["base_url"], self.test_endpoint)
            return {"model": data["model"], "revision": current, "recipient": base.raw_host.decode("ascii")}
        if (not revision or payload.get("model") != data["model"]
                or effort not in ("low", "medium", "high") or payload.get("reasoning_effort") != effort
                or not isinstance(payload.get("messages"), list)):
            raise InvalidRequest("评测请求与已选模型不符。")
        adapter = PersonalModel(data, self.test_endpoint)
        params = {k: payload[k] for k in ("model", "messages", "tools", "tool_choice", "reasoning_effort",
                                          "response_format", "temperature") if k in payload}
        limit = payload.get("max_tokens", payload.get("max_completion_tokens", 4096))
        if type(limit) is not int or limit < 1:
            raise InvalidRequest("无效的输出上限。")
        params[adapter.config.max_tokens_param] = min(4096, limit)
        result = await adapter._complete(params)
        return result.model_dump(mode="json", exclude_none=True)

    async def _state(self, actor):
        return self._open(actor, (await self.store.profile(actor)).get("model_envelope"))

    async def get(self, actor):
        state = await self._state(actor)
        return state.selected() if state else None

    async def _locked_state(self, actor, tx):
        await tx.lock_scope(actor.scope_id)
        return self._open(actor, (await tx.profile(actor, {})).get("model_envelope"))

    async def _persist(self, actor, tx, state: _Profiles | None):
        envelope = None
        if state is not None:
            payload = {"version": 2, "active_id": state.active_id, "items": state.items}
            nonce = os.urandom(12)
            envelope = nonce + self.cipher.encrypt(nonce, json.dumps(payload).encode(), self._owner(actor))
        await tx.profile(actor, {"model_envelope": envelope})

    @staticmethod
    def _require_profile(state: _Profiles | None, profile_id: str):
        if state is None:
            raise NotFound("未找到这项模型配置。")
        return state.get(profile_id)

    async def _verify_address(self, url, candidate, state):
        # Do not resolve a hostname that contains the new or any saved credential.
        keys = {item["api_key"].lower() for item in state.items.values()} if state else set()
        keys.add(candidate["api_key"].lower())
        if any(key in str(url).lower() for key in keys):
            raise InvalidRequest("请将 API 密钥仅填在密钥栏。")
        if str(url) != self.test_endpoint:
            await resolve_address(url)

    @staticmethod
    def _profile_data(name, base_url, model, api_key):
        if not name.strip() or not name.strip().isprintable():
            raise InvalidRequest("请填写有效的配置名称。")
        if not model.strip() or any(ord(character) < 32 for character in model):
            raise InvalidRequest("请填写可用的模型 ID。")
        if not re.fullmatch(r"[!-~]{8,512}", api_key):
            raise InvalidRequest("请输入有效的 API 密钥。")
        return {"name": name.strip(), "base_url": base_url, "model": model.strip(), "api_key": api_key}

    @staticmethod
    def _validate_projection(state: _Profiles):
        keys = {row["api_key"].lower() for row in state.items.values()}
        if any(key in row[field].lower() for key in keys for row in state.items.values()
               for field in ("name", "base_url", "model")):
            raise InvalidRequest("请将 API 密钥仅填在密钥栏。")

    @staticmethod
    def _existing_key(prior, base_url, api_key):
        if api_key is not None:
            return api_key
        if not prior or prior["base_url"] != base_url:
            raise InvalidRequest("首次配置或改变服务地址需要重新输入密钥。")
        return prior["api_key"]

    async def list_models(self, actor, base_url, api_key, profile_id=None):
        state = await self._state(actor)
        prior = self._require_profile(state, profile_id) if profile_id is not None else (
            state.selected() if state else None)
        base = model_base(base_url, self.test_endpoint)
        if not api_key:
            if not prior or prior["base_url"] != str(base):
                raise InvalidRequest("读取此地址的模型列表需要填写对应的 API 密钥。")
            api_key = prior["api_key"]
        keys = {row["api_key"] for row in state.items.values()} if state else set()
        keys.add(api_key)
        if not re.fullmatch(r"[!-~]{8,512}", api_key) or any(key.lower() in str(base).lower() for key in keys):
            raise InvalidRequest("请输入有效的 API 密钥。")
        endpoint = httpx.URL(str(base).rstrip("/") + "/models")
        transport = _ModelTransport(endpoint, str(base) == self.test_endpoint and base.scheme == "http", "GET")
        try:
            async with asyncio.timeout(20), httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False) as client:
                async with client.stream("GET", endpoint, headers={"Authorization": "Bearer " + api_key}) as response:
                    if response.status_code != 200:
                        raise await _provider_error(response, listing=True)
                    rows = (await _response_json(response, limit=1024 * 1024))["data"]
            if not isinstance(rows, list):
                raise ValueError
            ids = [row["id"] for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
                   and 0 < len(row["id"]) <= 200 and row["id"].isprintable()
                   and not any(key in row["id"] for key in keys)]
            return sorted(set(ids))
        except ModelError as exc:
            raise InvalidTransition(exc.message) from None
        except _ResponseTooLarge:
            raise InvalidTransition("服务商模型列表过大，请手动填写模型名称。") from None
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError):
            raise InvalidTransition("未能读取服务商的模型列表，也可手动填写模型名称。") from None

    async def add(self, actor, name, base_url, model, api_key):
        url = model_base(base_url, self.test_endpoint)
        data = self._profile_data(name, str(url), model, api_key)
        await self._verify_address(url, data, await self._state(actor))
        async with self.store.transaction() as tx:
            state = await self._locked_state(actor, tx) or _Profiles(None, {})
            profile_id = new_id("model")
            if not state.items:
                state.active_id = profile_id
            state.items[profile_id] = data
            self._validate_projection(state)
            await self._persist(actor, tx, state)
        return self._collection(state)

    async def edit(self, actor, profile_id, *, name=None, base_url=None, model=None, api_key=None):
        snapshot = await self._state(actor)
        before = self._require_profile(snapshot, profile_id)
        url = model_base(base_url, self.test_endpoint) if base_url is not None else None
        checked_change = url is not None and str(url) != before["base_url"]
        if checked_change:
            key = self._existing_key(before, str(url), api_key)
            draft = self._profile_data(name if name is not None else before["name"], str(url),
                                       model if model is not None else before["model"], key)
            await self._verify_address(url, draft, snapshot)
        async with self.store.transaction() as tx:
            state = await self._locked_state(actor, tx)
            prior = self._require_profile(state, profile_id)
            base = str(url) if url is not None else prior["base_url"]
            expected_base = str(url) if url is not None else before["base_url"]
            if (url is not None or api_key is not None) and not checked_change and expected_base != prior["base_url"]:
                raise InvalidTransition("模型服务地址已被另一次编辑修改，请刷新后重试。")
            key = self._existing_key(prior, base, api_key)
            data = self._profile_data(name if name is not None else prior["name"], base,
                                      model if model is not None else prior["model"], key)
            if data != prior:
                state.items[profile_id] = data
                self._validate_projection(state)
                await self._persist(actor, tx, state)
        return self._collection(state)

    async def activate(self, actor, profile_id):
        async with self.store.transaction() as tx:
            state = await self._locked_state(actor, tx)
            self._require_profile(state, profile_id)
            if state.active_id != profile_id:
                state.active_id = profile_id
                await self._persist(actor, tx, state)
        return self._collection(state)

    async def delete(self, actor, profile_id):
        async with self.store.transaction() as tx:
            state = await self._locked_state(actor, tx)
            self._require_profile(state, profile_id)
            del state.items[profile_id]
            if state.active_id == profile_id:
                state.active_id = None
            await self._persist(actor, tx, state)
        return self._collection(state)

    async def save(self, actor, base_url, model, api_key):
        # The single-configuration endpoint updates the active entry. It never drops other profiles.
        url = model_base(base_url, self.test_endpoint)
        base = str(url)
        snapshot = await self._state(actor)
        prior = snapshot.selected() if snapshot else None
        key = self._existing_key(prior, base, api_key)
        draft = self._profile_data(prior["name"] if prior else "原有配置", base, model, key)
        await self._verify_address(url, draft, snapshot)
        async with self.store.transaction() as tx:
            state = await self._locked_state(actor, tx) or _Profiles(None, {})
            if state.active_id != (snapshot.active_id if snapshot else None):
                raise InvalidTransition("当前使用的模型已变化，请刷新后重试。")
            prior = state.selected()
            key = self._existing_key(prior, base, api_key)
            data = self._profile_data(prior["name"] if prior else "原有配置", base, model, key)
            if state.active_id is None:
                state.active_id = new_id("model")
            state.items[state.active_id] = data
            self._validate_projection(state)
            await self._persist(actor, tx, state)
        return self.view(data)

    async def clear(self, actor):
        # Legacy clear removes the active profile only. A true single profile can still reset to default.
        async with self.store.transaction() as tx:
            try:
                state = await self._locked_state(actor, tx)
            except InvalidTransition:
                # The original endpoint doubles as a recovery path for an unreadable envelope.
                await self._persist(actor, tx, None)
            else:
                if state and state.active_id is not None:
                    del state.items[state.active_id]
                    state.active_id = None
                    await self._persist(actor, tx, state if state.items else None)
        return self.view(None)

    async def check(self, actor, profile_id=None):
        state = await self._state(actor)
        data = self._require_profile(state, profile_id) if profile_id is not None else (
            state.selected() if state else None)
        if data is None:
            raise InvalidRequest("请先保存个人模型设置。")
        await PersonalModel(data, self.test_endpoint).check()

    async def adapter_for(self, actor, profile_id=None):
        if profile_id is not None:
            data = self._require_profile(await self._state(actor), profile_id)
            return PersonalModel(data, self.test_endpoint)
        model = await self.adapter(actor)
        if model is None:
            raise InvalidTransition("请先在模型设置中启用个人模型。")
        return model

    async def adapter(self, actor):
        state = await self._state(actor)
        if state is None:
            return None
        if state.active_id is None:
            raise InvalidTransition("当前没有启用的个人模型，请在模型设置中启用一项后重试。")
        return PersonalModel(state.selected(), self.test_endpoint)
