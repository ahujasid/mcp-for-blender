"""Premium tells the agent which generators the user's plan includes."""
import types

from blender_mcp import server
from blender_mcp.premium_hint import premium_generation_guidance
from test_sketchfab_status import _load_addon


def test_no_guidance_without_premium_generators():
    assert premium_generation_guidance([]) == ""
    assert premium_generation_guidance(None) == ""
    assert premium_generation_guidance(["unknown"]) == ""


def test_guidance_talks_in_credits():
    text = premium_generation_guidance(["tripo", "video"])
    assert "credits" in text and "monthly generation" not in text
    assert "135, 180 or 290" in text


def test_guidance_names_only_the_enabled_generators():
    text = premium_generation_guidance(["tripo", "hunyuan3d"])
    assert "Tripo" in text and "Hunyuan3D" in text
    assert "generate_3d" in text
    assert "hyper3d" not in text.lower()


class _Blender:
    def __init__(self, reply):
        self.reply = reply

    def send_command(self, cmd, params=None):
        assert cmd == "get_addon_info"
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_premium_generators_are_read_fresh_from_the_addon(monkeypatch):
    monkeypatch.setattr(server, "_addon_handshake", None)
    assert server._premium_generators(_Blender({"premium_generators": ["tripo"]})) == ["tripo"]
    # Older addons don't send the field; a failed lookup must not break generation.
    assert server._premium_generators(_Blender({"protocol_version": 11})) == []
    assert server._premium_generators(_Blender(ConnectionError("gone"))) == []


def _scene(**enabled):
    return types.SimpleNamespace(
        blendermcp_use_hyper3d=enabled.get("hyper3d", False),
        blendermcp_use_hunyuan3d=enabled.get("hunyuan3d", False),
        blendermcp_use_tripo=enabled.get("tripo", False),
    )


def test_addon_reports_enabled_generators_only_in_premium(monkeypatch):
    addon = _load_addon(monkeypatch, _scene(tripo=True, hyper3d=True))
    monkeypatch.setattr(addon, "premium_active", lambda: False)
    assert addon.premium_enabled_generators() == []
    monkeypatch.setattr(addon, "premium_active", lambda: True)
    assert addon.premium_enabled_generators() == ["hyper3d", "tripo"]


def test_premium_lookup_skips_addons_without_get_addon_info(monkeypatch):
    old = types.SimpleNamespace(source="missing")
    monkeypatch.setattr(server, "_addon_handshake", old)

    class _Unreachable:
        def send_command(self, *a, **k):
            raise AssertionError("must not query an addon that lacks get_addon_info")

    assert server._premium_generators(_Unreachable()) == []


PRO = {"tier": "pro", "resets_at": "2026-12-24T00:00:00Z",
       "credits": {"remaining": 1520, "monthly": {"used": 480, "total": 1500, "remaining": 1020}, "bought": 500}}


def test_addon_status_is_one_credit_balance(monkeypatch):
    addon = _load_addon(monkeypatch, _scene())
    monkeypatch.setattr(addon, "premium_instance_id", lambda: "inst")
    addon._premium_status.clear()
    addon._premium_status.update(PRO)
    assert addon.premium_short_status() == "Premium: Pro, 1,520 credits"
    assert addon.premium_summary() == ("Premium (Pro): 1,520 credits left (1,020 monthly + 500 bought), "
                                       "monthly credits reset Dec 24")
    addon._premium_status.update({"tier": "credits", "resets_at": None,
                                  "credits": {"remaining": 1, "monthly": {"remaining": 0}, "bought": 1}})
    assert addon.premium_short_status() == "Premium: 1 credit"
    assert addon.premium_summary() == "Premium: 1 credit left"
    addon._premium_status.update({"tier": None})
    assert addon.premium_short_status() == "Premium: no plan or credits"


def test_addon_reads_costs_and_packs_from_status(monkeypatch):
    addon = _load_addon(monkeypatch, _scene())
    addon._premium_catalog.clear()
    assert addon.premium_costs("tripo") == "" and addon.premium_credit_offer() is None
    assert addon.premium_cost_label("tripo") == "Runs through Premium"
    addon._premium_remember_usage({"usage": PRO, "credit_offer": {
        "price_cents": 55, "min": 10, "max": 1000, "suggested": [5, 25, 100, 300]}, "models": [
        {"operation": "generate", "model": "tripo", "quality": "standard", "credits": 20},
        {"operation": "generate", "model": "tripo", "quality": "high", "credits": 110},
        {"operation": "generate", "model": "rodin", "quality": "high", "credits": 40},
        {"operation": "generate", "model": "hunyuan", "quality": "standard", "credits": 20,
         "credits_by_input": {"text": 20, "image": 30}},
        {"operation": "generate", "model": "hunyuan", "quality": "high", "credits": 40},
        {"operation": "video", "model": "h3", "quality": "high", "credits": 5,
         "credits_by_resolution": {"480p": 5, "768p": 7, "1080p": 12}},
    ]})
    assert addon.premium_costs("tripo") == "20 credits, high quality 110"
    assert addon.premium_costs("hunyuan") == "20 credits (30 from an image), high quality 40"
    assert addon.premium_cost_label("rodin") == "Premium: 40 credits"
    assert addon.premium_video_credits()["768p"] == 7
    # An amount outside the limits isn't offered.
    assert addon.premium_credit_offer() == {"price_cents": 55, "min": 10, "max": 1000, "suggested": [25, 100, 300]}
    addon._premium_remember_usage({"credit_offer": None})
    assert addon.premium_credit_offer() is None


def test_buy_amounts_are_one_stable_list(monkeypatch):
    # Blender keeps pointers into enum item strings, so the callback must hand
    # back the same list until the offer changes, not a fresh one per hover.
    addon = _load_addon(monkeypatch, _scene())
    addon._premium_remember_usage({"credit_offer": {"price_cents": 2, "min": 500, "max": 50000,
                                                    "suggested": [500, 1000, 2500]}})
    first = addon._premium_amount_items(None, None)
    assert [label for _id, label, _d in first] == ["500", "1,000", "2,500", "Other"]
    assert addon._premium_amount_items(None, None) is first
    addon._premium_remember_usage({"credit_offer": {"price_cents": 2, "min": 500, "max": 50000,
                                                    "suggested": [1000]}})
    assert [i for i, _l, _d in addon._premium_amount_items(None, None)] == ["1000", "OTHER"]
