"""La API de hoy, vista como la servía origin/main, para los dorados de regresión (fix/semaforo-sin-dato).

«No medible» (sin precio en Vendure, sin foto, sin nombre, otra moneda) salió de «Sin dato»: en la base esas filas
siguen siendo `sin_dato`, pero la API ahora las cuenta en `colors.no_medible` y `color=sin_dato` ya no las trae (las
trae `color=no_medible`). Es un cambio buscado, no aditivo. Para que el dorado siga probando que TODO lo demás quedó
igual, acá se deshace exactamente ese cambio y nada más:

  * todo dict con `sin_dato` y `no_medible` (los `colors` de la tabla, de la corrida y de Salud) vuelve a sumarlos;
  * `color=sin_dato` se pide también como `color=no_medible` y se juntan los items en el orden de la tabla.

Dic-2026 (fix/sin-competencia-verde): los chips y el filtro `color` de /snapshots usan el color MOSTRADO (sin color
real: el estimado, o verde «sin competencia»). Para el dorado se vuelve al color REAL guardado: los `colors` se cuentan
con el `color` de cada item y `color=X` trae los items cuyo color real es X (en el orden de la tabla).
"""

from __future__ import annotations

from collections import Counter
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit


def fold_no_medible(value: Any) -> Any:
    if isinstance(value, dict):
        out = {k: fold_no_medible(v) for k, v in value.items()}
        if isinstance(out.get("sin_dato"), int) and isinstance(out.get("no_medible"), int):
            out["sin_dato"] += out.pop("no_medible")
        return out
    if isinstance(value, list):
        return [fold_no_medible(v) for v in value]
    return value


def _table_order(item: dict) -> tuple:
    """El ORDER BY de /snapshots: con margen real primero, después con estimado, después por nombre."""
    est, guess = item.get("est_margin_pct"), item.get("estimated_margin_pct")
    return (est is None, est or 0.0, guess is None, guess or 0.0, (item.get("product") or {}).get("name") or "")


def _real_colors(client, path: str, body: dict) -> dict:
    """`colors` y, con `color=X`, los items de /snapshots según el color REAL guardado (no el mostrado)."""
    url = urlsplit(path)
    params = dict(parse_qsl(url.query))
    color = params.pop("color", None)
    # Los chips no los acotan `status` ni `q` (solo el resto de los filtros); los items sí.
    status, q = params.pop("status", None), params.pop("q", None)
    full = client.get(f"{url.path}?{urlencode({**params, 'page': '0', 'page_size': '200'})}").json()
    assert not full["has_more"], f"{path}: el dorado no entra en una página"
    real = Counter(i["color"] for i in full["items"])
    colors = {**{k: 0 for k in body["colors"]}, **real}
    no_medible = sum(1 for i in full["items"] if i["color"] == "sin_dato" and i.get("unmeasurable"))
    colors["sin_dato"] = int(real.get("sin_dato", 0)) - no_medible
    colors["no_medible"] = no_medible
    body["colors"] = colors
    if color in ("verde", "amarillo", "rojo", "sin_dato"):
        assert status is None and q is None, f"{path}: el dorado no combina color con status/q"
        keep = [i for i in full["items"] if i["color"] == color and (color != "sin_dato" or not i.get("unmeasurable"))]
        page, size = int(body["page"]), int(body["page_size"])
        body["total"] = len(keep)
        body["items"] = keep[page * size:(page + 1) * size]
        body["has_more"] = (page + 1) * size < body["total"]
    return body


def get_as_origin_main(client, path: str) -> Any:
    body = client.get(path).json()
    if "/snapshots" in path and isinstance(body, dict) and "colors" in body and "items" in body:
        body = _real_colors(client, path, body)
    if "color=sin_dato" in path:
        extra = client.get(path.replace("color=sin_dato", "color=no_medible")).json()
        body["items"] = sorted([*body["items"], *extra["items"]], key=_table_order)
        body["total"] += extra["total"]
        body["has_more"] = (body["page"] + 1) * body["page_size"] < body["total"]
    return fold_no_medible(body)
