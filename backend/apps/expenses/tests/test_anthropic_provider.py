"""
Anthropic への読取リクエストの形（ネットワークなし。SDK のクライアントを差し替えて、送る中身と応答の扱いだけを確かめる）。

Claude Sonnet 5.5 / Opus 5.5 は、ツールの強制呼び出し（tool_choice で名前を指定）を 400 で断る。
2026-12-01 に本番で全部の読取が「AI のエラー (400)」になったので、構造化出力（output_config.format）で受け取る形を固定する。
"""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from apps.expenses.ocr import providers
from apps.expenses.ocr.schema import RECEIPT_SCHEMA

ACCOUNTS = [{"key": "supplies", "name": "消耗品費"}, {"key": "purchases", "name": "仕入高"}]
TODAY = date(2026, 12, 1)


def payload(**over) -> dict:
    base = {
        "is_receipt": True, "receipt_count": 1, "date": "2026-11-30", "vendor": "酒のやまや", "total_amount": "3300", "tax_amount": "300",
        "tax_breakdown": [{"rate": "10", "taxable_incl": "3300", "tax": "300"}], "invoice_registration_number": None, "payment_method": "cash",
        "summary": "お酒", "suggested_accounts": [{"key": "purchases", "reason": "お客様に出すお酒"}], "missing_fields": [], "warnings": [],
    }
    base.update(over)
    return base


def message(data: dict | None, *, stop_reason: str = "end_turn", text: str | None = None):
    """SDK の応答の代わり。考えた分（thinking）のブロックが本文の前に付く。"""
    body = text if text is not None else json.dumps(data, ensure_ascii=False)
    return SimpleNamespace(stop_reason=stop_reason, usage=SimpleNamespace(input_tokens=2000, output_tokens=400),
                           content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=body)])


class FakeMessages:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.replies.pop(0)


def read(replies, **provider_kwargs):
    fake = FakeMessages(replies)
    p = providers.AnthropicProvider("sk-test", "claude-sonnet-5-5", "claude-opus-5-5", **provider_kwargs)
    with mock.patch.object(providers.AnthropicProvider, "_client", return_value=SimpleNamespace(messages=fake)):
        return p.read(b"\xff\xd8fake-jpeg", "image/jpeg", accounts=ACCOUNTS, today=TODAY), fake


class AnthropicRequestTests(SimpleTestCase):
    def test_reads_with_structured_output_and_no_forced_tool(self):
        r, fake = read([message(payload())])
        self.assertEqual(len(fake.calls), 1)
        kw = fake.calls[0]
        # 強制のツール呼び出しは送らない（新しいモデルは 400 で断る）
        self.assertNotIn("tool_choice", kw)
        self.assertNotIn("tools", kw)
        self.assertEqual(kw["output_config"]["format"], {"type": "json_schema", "schema": RECEIPT_SCHEMA})
        self.assertEqual(kw["output_config"]["effort"], "low")
        self.assertEqual(kw["model"], "claude-sonnet-5-5")
        self.assertGreaterEqual(kw["max_tokens"], 8000)
        image, text = kw["messages"][0]["content"]
        self.assertEqual((image["type"], image["source"]["media_type"]), ("image", "image/jpeg"))
        self.assertIn("2026-12-01", text["text"])
        self.assertIn("purchases: 仕入高", text["text"])
        # 本文の JSON（thinking のブロックの後ろ）を読取結果にする
        self.assertEqual((str(r.total), r.vendor, r.date, r.model), ("3300", "酒のやまや", "2026-11-30", "claude-sonnet-5-5"))
        self.assertEqual(r.suggested_accounts[0]["key"], "purchases")
        self.assertGreater(r.cost_jpy, 0)

    def test_empty_effort_setting_leaves_model_default(self):
        _, fake = read([message(payload())], effort="")
        self.assertNotIn("effort", fake.calls[0]["output_config"])

    def test_second_pass_uses_fallback_model_at_its_default_effort(self):
        # 内訳の合計が合計と合わない → 高精度モデルで読み直す
        first = payload(tax_breakdown=[{"rate": "10", "taxable_incl": "3000", "tax": None}])
        r, fake = read([message(first), message(payload())])
        self.assertEqual([c["model"] for c in fake.calls], ["claude-sonnet-5-5", "claude-opus-5-5"])
        self.assertNotIn("effort", fake.calls[1]["output_config"])
        self.assertNotIn("tool_choice", fake.calls[1])
        self.assertEqual((r.model, str(r.total)), ("claude-opus-5-5", "3300"))
        self.assertFalse(any(w["code"] == "breakdown_mismatch" for w in r.warnings))

    def test_cut_off_or_unreadable_reply_becomes_manual_entry(self):
        for reply in (message(payload(), stop_reason="max_tokens"), message(None, text="{\"is_receipt\": tr"), message(None, text="")):
            with self.assertRaises(providers.OcrError) as cm:
                read([reply])
            self.assertFalse(cm.exception.retryable)

    def test_refusal_becomes_manual_entry(self):
        with self.assertRaises(providers.OcrError) as cm:
            read([message(None, stop_reason="refusal", text="")])
        self.assertIn("拒否", str(cm.exception))


class ReceiptSchemaTests(SimpleTestCase):
    """構造化出力で通るスキーマの形を保つ（オブジェクトは additionalProperties: false・全項目必須、type は配列にしない、数や文字数の制約は書かない）。"""

    def walk(self, node, path="$"):
        if isinstance(node, dict):
            yield path, node
            for k, v in node.items():
                yield from self.walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                yield from self.walk(v, f"{path}[{i}]")

    def test_schema_is_structured_output_compatible(self):
        banned = {"minimum", "maximum", "multipleOf", "minLength", "maxLength", "minItems", "maxItems", "pattern"}
        for path, node in self.walk(RECEIPT_SCHEMA):
            self.assertNotIsInstance(node.get("type"), list, path)
            self.assertFalse(banned & set(node), path)
            if node.get("type") == "object":
                self.assertIs(node.get("additionalProperties"), False, path)
                self.assertEqual(sorted(node["required"]), sorted(node["properties"]), path)
