from __future__ import annotations

from django.conf import settings
from rest_framework import serializers

from apps.core.exceptions import ApiError

from .models import CardTerminal, TerminalConfig, TerminalPayment, TerminalProviderKind


def _mask(value: str, keep: int = 4) -> str:
    if not value:
        return ""
    return "*" * 6 + value[-keep:]


def effective_mode(cfg: TerminalConfig) -> str:
    """画面に出す「いまの動き」: off / mock / mock_disabled / sandbox / production / production_blocked / incomplete"""
    if cfg.provider == TerminalProviderKind.NONE:
        return "off"
    if cfg.provider == TerminalProviderKind.MOCK:
        return "mock" if settings.CARD_TERMINAL_MOCK_ENABLED else "mock_disabled"
    if cfg.provider == TerminalProviderKind.SQUARE_POS:
        # 決済は Square のアプリでお客様がカードを読ませたときだけ（NOXIA からは決済会社へ送らない）ので、本番の送信止めの対象外
        return "square_pos" if cfg.square_application_id and cfg.square_pos_callback_url else "incomplete"
    if not cfg.square_access_token or not cfg.square_location_id:
        return "incomplete"
    if cfg.square_environment == "production":
        return "production" if settings.CARD_TERMINAL_LIVE_ENABLED else "production_blocked"
    return "sandbox"


class TerminalConfigSerializer(serializers.ModelSerializer):
    """アクセストークン・署名キーは末尾だけ返す。空文字で送られたら変更しない。"""

    square_access_token = serializers.CharField(write_only=True, required=False, allow_blank=True)
    square_webhook_signature_key = serializers.CharField(write_only=True, required=False, allow_blank=True)
    square_access_token_masked = serializers.SerializerMethodField()
    square_webhook_signature_key_masked = serializers.SerializerMethodField()
    webhook_path = serializers.SerializerMethodField()
    mode = serializers.SerializerMethodField()
    live_enabled = serializers.SerializerMethodField()
    mock_allowed = serializers.SerializerMethodField()

    class Meta:
        model = TerminalConfig
        fields = ["provider", "square_environment", "square_location_id", "square_access_token", "square_webhook_signature_key",
                  "square_access_token_masked", "square_webhook_signature_key_masked", "square_webhook_url",
                  "square_application_id", "square_pos_callback_url", "note",
                  "webhook_path", "mode", "live_enabled", "mock_allowed", "updated_at"]
        read_only_fields = ["updated_at"]

    def get_square_access_token_masked(self, obj):
        return _mask(obj.square_access_token)

    def get_square_webhook_signature_key_masked(self, obj):
        return _mask(obj.square_webhook_signature_key)

    def get_webhook_path(self, obj):
        token = obj.store.webhook_token
        return f"/api/terminals/webhook/{token}" if token else None

    def get_mode(self, obj):
        return effective_mode(obj)

    def get_live_enabled(self, obj):
        return bool(settings.CARD_TERMINAL_LIVE_ENABLED)

    def get_mock_allowed(self, obj):
        return bool(settings.CARD_TERMINAL_MOCK_ENABLED)

    def validate_square_environment(self, value):
        if value not in ("sandbox", "production"):
            raise serializers.ValidationError("sandbox か production を選んでください。")
        return value

    def validate_provider(self, value):
        if value == TerminalProviderKind.MOCK and not settings.CARD_TERMINAL_MOCK_ENABLED:
            raise ApiError("terminal_mock_disabled", "模擬端末はこのサーバーでは使えません（CARD_TERMINAL_MOCK_ENABLED）。", status=409)
        return value

    def validate_square_webhook_url(self, value):
        value = (value or "").strip()
        if value and not value.startswith("https://"):
            raise serializers.ValidationError("https:// で始まる URL を入れてください（Square に登録したものと同じ）。")
        return value

    def validate_square_pos_callback_url(self, value):
        value = (value or "").strip()
        if value and not value.startswith("https://"):
            raise serializers.ValidationError("https:// で始まる URL を入れてください（Square の Developer Console に登録したものと同じ）。")
        return value

    def validate_square_application_id(self, value):
        return (value or "").strip()


class CardTerminalSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    provider_label = serializers.CharField(source="get_provider_display", read_only=True)

    class Meta:
        model = CardTerminal
        fields = ["id", "name", "provider", "provider_label", "device_id", "status", "status_label", "pairing_code",
                  "pairing_expires_at", "paired_at", "is_active"]
        read_only_fields = ["provider", "device_id", "status", "pairing_code", "pairing_expires_at", "paired_at"]


class TerminalPaymentSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    terminal_name = serializers.CharField(source="terminal.name", read_only=True)
    is_mock = serializers.SerializerMethodField()
    change_amount = serializers.SerializerMethodField()
    checkout_number = serializers.SerializerMethodField()
    slip_number = serializers.IntegerField(source="visit.slip_number", read_only=True)
    visit_public_id = serializers.CharField(source="visit.public_id", read_only=True)
    checkout_public_id = serializers.SerializerMethodField()
    table_name = serializers.SerializerMethodField()
    requested_by_name = serializers.SerializerMethodField()
    handoff_url = serializers.SerializerMethodField()

    class Meta:
        model = TerminalPayment
        fields = ["id", "visit", "slip_number", "visit_public_id", "table_name", "terminal", "terminal_name", "provider", "is_mock", "amount", "cash_amount",
                  "cash_tendered", "card_fee", "card_fee_waived", "change_amount", "line_ids", "status", "status_label", "error_message", "provider_payment_id",
                  "provider_verified", "handoff_url",
                  "checkout", "checkout_number", "checkout_public_id", "requested_by_name", "created_at", "finished_at", "resolved_at", "resolution_note"]
        read_only_fields = fields

    def get_handoff_url(self, obj):
        """Square リーダー: 処理中のあいだだけ、Square のアプリを開く URL（もう一度開くのにも使う）。"""
        if obj.provider != TerminalProviderKind.SQUARE_POS:
            return None
        from . import services

        try:
            return services.square_pos_handoff_url(obj)
        except ApiError:
            return None

    def get_is_mock(self, obj):
        return obj.provider == TerminalProviderKind.MOCK

    def get_change_amount(self, obj):
        if obj.cash_amount and obj.cash_tendered is not None:
            return str(obj.cash_tendered - obj.cash_amount)
        return "0"

    def get_checkout_public_id(self, obj):
        return obj.checkout.public_id if obj.checkout_id else None

    def get_checkout_number(self, obj):
        return obj.checkout.number if obj.checkout_id else None

    def get_table_name(self, obj):
        return obj.visit.table.name if obj.visit.table_id else ""

    def get_requested_by_name(self, obj):
        u = obj.requested_by
        if u is None:
            return ""
        return getattr(u, "display_name", "") or u.get_username()
