"""Linha de lista com nome acima de 24 caracteres: o clique devolve o nome inteiro."""

import sys
from unittest.mock import MagicMock

# official.py importa os models (banco) no topo; aqui só o formato importa.
for _mod in ("z1monitoring_models.models.messages", "z1monitoring_models.models.waid_messageid_rel"):
    sys.modules.setdefault(_mod, MagicMock())

from whatsapp_client import official  # noqa: E402


def _clique(item):
    return official.decode_msg(
        {
            "from": "5549999990000",
            "type": "interactive",
            "id": "wamid.1",
            "interactive": {"type": "list_reply", "list_reply": {"id": item["id"], "title": item["title"]}},
        }
    )


def test_nomes_que_so_diferem_depois_do_24o_caractere_voltam_inteiros():
    """09/12/2026: "Ricardo Dalla Costa UND01" e "UND02" viravam o mesmo título,
    o clique casava com as duas granjas e o bot reabria a lista em loop."""
    rows = ["Ricardo Dalla Costa UND01", "Ricardo Dalla Costa UND02"]
    payload = official.list_rows_payload(rows)
    assert [p["title"] for p in payload] == ["Ricardo Dalla Costa UND…"] * 2
    assert [p["description"] for p in payload] == rows
    assert [_clique(p).text for p in payload] == rows
    assert all(len(_clique(p).unique_id) == 32 for p in payload)


def test_linha_curta_nao_muda():
    payload = official.list_rows_payload(["Alarmes ocorridos"])
    assert set(payload[0]) == {"id", "title"} and "+" not in payload[0]["id"]
    assert _clique(payload[0]).text == "Alarmes ocorridos"


def test_clique_em_lista_antiga_usa_o_titulo():
    item = {"id": "3437712b9441402687e95abb9cfb3a51", "title": "Ricardo Dalla Costa UND…"}
    assert _clique(item).text == "Ricardo Dalla Costa UND…"


def test_texto_longo_demais_pro_id_fica_no_titulo_e_na_descricao():
    longo = "G" * 190
    item = official.list_rows_payload([longo])[0]
    assert "+" not in item["id"] and len(item["description"]) == 72
