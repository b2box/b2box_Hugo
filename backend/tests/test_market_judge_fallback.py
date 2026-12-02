"""El juez del semáforo pasa al proveedor de respaldo (PM_LLM_FALLBACK_*) cuando el principal contesta 401/402/403.

Prod 23-nov: OpenRouter contestó 402 (sin crédito), cada producto sumó una falla y la corrida se cortó sin IDÉNTICO.
"""
from __future__ import annotations

import pytest
from sqlmodel import SQLModel

from app import llm_usage
from app.config import Settings
from app.db.session import engine
from app.pricing import market_judge
from tests.test_market_judge_retry import _answer, _Client, _Http, _judge


def _settings(**over) -> Settings:
    base = dict(vendure_api_url="https://example.invalid/admin-api", pm_llm_base_url="https://openrouter.ai/api/v1",
                pm_llm_api_key="k", pm_llm_model="google/gemini-2.5-flash-lite",
                pm_llm_fallback_base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                pm_llm_fallback_api_key="k2", pm_llm_fallback_model="qwen3-vl-plus",
                pm_llm_fallback_price_in_per_m=1.0, pm_llm_fallback_price_out_per_m=2.0)
    return Settings(**(base | over))


@pytest.fixture
def world(monkeypatch):
    SQLModel.metadata.create_all(engine)  # el cupo diario vive en `settings`
    monkeypatch.setattr(market_judge, "_RETRY_429_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(market_judge, "get_settings", lambda: _settings())
    client = _Client(_answer())
    client.close = _noop
    made: list[bool] = []

    def make_client(*, fallback: bool = False):
        made.append(fallback)
        return client

    monkeypatch.setattr(market_judge, "make_client", make_client)
    usage: list[dict] = []

    async def record(**kw):
        usage.append(kw)

    monkeypatch.setattr(llm_usage, "record_async", record)
    return client, made, usage


async def _noop():
    return None


@pytest.mark.parametrize("status", [402, 401, 403])
async def test_sin_credito_o_sin_permiso_va_al_respaldo_y_no_es_falla(world, status):
    fallback, made, usage = world
    primary = _Client(_Http(status))

    result, outcomes = await _judge(primary)

    assert set(result.verdicts) == {"MLA1"} and primary.calls == 1 and fallback.calls == 1
    assert made == [True]
    assert outcomes == [(market_judge.OUTCOME_OK, "")]                   # no suma al corte de 20 fallas
    # Se registra con el proveedor, el modelo y los precios del respaldo.
    assert result.model == "qwen3-vl-plus" and result.cost_usd == pytest.approx((100 * 1.0 + 10 * 2.0) / 1e6)
    assert usage[0]["model"] == "qwen3-vl-plus" and usage[0]["provider"] == llm_usage.provider_of_base_url(
        "dashscope-intl.aliyuncs.com")


async def test_el_respaldo_lleva_su_modelo_y_su_extra_body(world):
    fallback, _, _ = world
    seen: list[dict] = []
    create = fallback.chat.completions.create

    async def spy(**request):
        seen.append(request)
        return await create(**request)

    fallback.chat.completions.create = spy
    await _judge(_Client(_Http(402)))
    assert seen[0]["model"] == "qwen3-vl-plus"
    assert seen[0]["extra_body"] == {"enable_thinking": False}             # el default de Qwen, no el de OpenRouter


@pytest.mark.parametrize("status", [400, 500])
async def test_otro_error_no_va_al_respaldo(world, status):
    fallback, made, _ = world
    result, outcomes = await _judge(_Client(_Http(status)))
    assert result is None and fallback.calls == 0 and made == []
    assert outcomes[0][0] == market_judge.OUTCOME_ERROR


async def test_sin_respaldo_configurado_un_402_es_falla_como_antes(world, monkeypatch):
    fallback, made, _ = world
    monkeypatch.setattr(market_judge, "get_settings", lambda: _settings(pm_llm_fallback_model=""))
    result, outcomes = await _judge(_Client(_Http(402)))
    assert result is None and made == [] and outcomes == [(market_judge.OUTCOME_ERROR, "HTTP 402, code=-")]


async def test_un_respaldo_http_queda_apagado(world, monkeypatch):
    _, made, _ = world
    monkeypatch.setattr(market_judge, "get_settings",
                        lambda: _settings(pm_llm_fallback_base_url="http://llm.invalid/v1"))
    result, _ = await _judge(_Client(_Http(402)))
    assert result is None and made == []


async def test_si_el_respaldo_tambien_falla_es_una_falla(world):
    fallback, _, _ = world
    fallback.outcomes = [_Http(402)]
    result, outcomes = await _judge(_Client(_Http(402)))
    assert result is None and outcomes[0] == (market_judge.OUTCOME_ERROR, "HTTP 402, code=-")
