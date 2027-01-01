import base64
import json
from pathlib import Path

import pytest

from v2portal.models import Group
from v2portal.storage import ConfigStore
from v2portal.subs.parser import _userinfo, import_subscription, parse_payload, update_subscription


FIXTURE_LINKS = [
    "vless://00000000-0000-0000-0000-000000000002@5.6.7.8:443?security=tls&sni=vl.example.com&type=ws&path=%2Fvless#vless-node",
    "trojan://password123@9.10.11.12:443?security=tls&sni=tj.example.com#trojan-node",
    "socks://user:pass@17.18.19.20:1080#socks-node",
    "http://user:pass@21.22.23.24:8080#http-node",
    "hysteria2://h2pass@31.32.33.34:443?insecure=1&sni=h2.example.com#hysteria2-node",
    "tuic://00000000-0000-0000-0000-000000000003:tuicpass@35.36.37.38:443?congestion_control=bbr&alpn=h3&sni=tuic.example.com#tuic-node",
]


def test_parse_payload_plain():
    assert parse_payload("\n".join(FIXTURE_LINKS) + "\n") == FIXTURE_LINKS


def test_parse_payload_base64():
    body = "\n".join(FIXTURE_LINKS)
    b64 = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    assert parse_payload(b64) == FIXTURE_LINKS


def test_parse_payload_plain_text_is_not_base64():
    assert parse_payload("hello world\nsecond line\n") == ["hello world", "second line"]


@pytest.mark.parametrize("body", [None, b"vless://x", 123])
def test_parse_payload_rejects_non_text(body):
    with pytest.raises(ValueError, match="payload must be text"):
        parse_payload(body)


def test_userinfo_normalizes_malformed_counters_and_expiry():
    traffic, expires = _userinfo(
        {
            "subscription-userinfo": (
                "upload=-1; download=2; total=bad; "
                "expire=999999999999999999999999"
            )
        }
    )
    assert traffic == 2
    assert expires is None


def test_sample_fixture_imports_all_protocols():
    fixture = Path(__file__).parent / "fixtures" / "sample_subscription.txt"
    sub, profiles, errors = import_subscription("S", fixture.as_uri())
    assert not errors
    kinds = {p.kind for p in profiles}
    assert {"vless", "trojan", "socks", "http", "hysteria2", "tuic"} <= kinds
    assert sub.profile_ids == [p.id for p in profiles]


def test_import_xray_json_subscription(tmp_path):
    body = json.dumps(
        [
            {
                "remarks": "json-vless",
                "outbounds": [
                    {
                        "protocol": "vless",
                        "tag": "proxy",
                        "settings": {
                            "vnext": [
                                {
                                    "address": "node.example.com",
                                    "port": 443,
                                    "users": [{"id": "00000000-0000-0000-0000-000000000001"}],
                                }
                            ]
                        },
                    },
                    {"protocol": "freedom", "tag": "direct"},
                ],
            },
            {
                "remark": "json-ss",
                "protocol": "shadowsocks",
                "settings": {
                    "servers": [
                        {
                            "address": "ss.example.com",
                            "port": 8388,
                            "method": "aes-128-gcm",
                            "password": "password",
                        }
                    ]
                },
            },
        ]
    )
    path = tmp_path / "xray.json"
    path.write_text(body)

    sub, profiles, errors = import_subscription("JSON", path.as_uri())

    assert not errors
    assert [profile.name for profile in profiles] == ["json-vless", "json-ss"]
    assert all(profile.kind == "manual" for profile in profiles)
    assert all(profile.engine == "xray" for profile in profiles)
    assert all(profile.share_link.startswith("xray-json://") for profile in profiles)
    assert all("tag" not in profile.outbound for profile in profiles)
    assert sub.profile_ids == [profile.id for profile in profiles]


def test_import_xray_json_reports_unsupported_nodes(tmp_path):
    path = tmp_path / "xray.json"
    path.write_text(json.dumps([{"remarks": "direct-only", "outbounds": [{"protocol": "freedom"}]}]))

    _sub, profiles, errors = import_subscription("JSON", path.as_uri())

    assert profiles == []
    assert errors == ["json node 1: config has no supported proxy outbound"]


def test_import_subscription(tmp_path):
    f = tmp_path / "sub.txt"
    f.write_text("\n".join(FIXTURE_LINKS))
    sub, profiles, errors = import_subscription("S", f.as_uri())
    assert not errors
    assert len(profiles) == len(FIXTURE_LINKS)
    assert sub.profile_ids == [p.id for p in profiles]
    assert all(p.subscription_id == sub.id for p in profiles)


def test_import_subscription_reports_bad_links(tmp_path):
    f = tmp_path / "sub.txt"
    f.write_text("foo://bar\n" + FIXTURE_LINKS[0])
    _sub, profiles, errors = import_subscription("S", f.as_uri())
    assert len(profiles) == 1
    assert len(errors) == 1


def test_import_subscription_reports_malformed_handler_errors(tmp_path):
    f = tmp_path / "sub.txt"
    f.write_text("vmess://not-base64\n" + FIXTURE_LINKS[0])

    _sub, profiles, errors = import_subscription("S", f.as_uri())

    assert len(profiles) == 1
    assert len(errors) == 1


def test_update_rejects_all_invalid_payload_without_pruning(tmp_path):
    f = tmp_path / "sub.txt"
    f.write_text(FIXTURE_LINKS[0])
    store = ConfigStore(tmp_path / "config.json")
    store.load()

    sub, profiles, errors = import_subscription("S", f.as_uri())
    assert not errors
    store.add_subscription(sub)
    store.add_profile(profiles[0])
    group = store.add_group(Group(name="G", type="single", profile_ids=[profiles[0].id]))

    f.write_text("not-a-supported-share-link")
    with pytest.raises(ValueError, match="no valid profiles"):
        update_subscription(store, sub.id)

    assert store.config.profiles == profiles
    assert group.profile_ids == [profiles[0].id]


def test_update_deletes_vanished_and_prunes_groups(tmp_path):
    f = tmp_path / "sub.txt"
    f.write_text("\n".join(FIXTURE_LINKS[:3]))
    store = ConfigStore(tmp_path / "config.json")
    store.load()

    sub, profiles, errors = import_subscription("S", f.as_uri())
    assert not errors
    store.add_subscription(sub)
    for p in profiles:
        store.add_profile(p)
    profiles[0].name = "Custom"
    group = store.add_group(Group(name="G", type="balancer", profile_ids=[p.id for p in profiles]))

    # third node vanishes upstream
    f.write_text("\n".join(FIXTURE_LINKS[:2]))
    new_profiles, errors = update_subscription(store, sub.id)
    assert not errors
    assert len(new_profiles) == 2
    assert new_profiles[0].name == "Custom"  # name preserved for unchanged node
    assert set(group.profile_ids) == {p.id for p in new_profiles}
    assert len([p for p in store.config.profiles if p.subscription_id == sub.id]) == 2

def test_empty_refresh_does_not_prune_existing_nodes(tmp_path):
    f = tmp_path / "sub.txt"
    f.write_text(FIXTURE_LINKS[0])
    store = ConfigStore(tmp_path / "config.json")
    store.load()
    sub, profiles, _ = import_subscription("S", f.as_uri())
    store.add_subscription(sub)
    store.add_profile(profiles[0])
    group = store.add_group(Group(name="G", type="single", profile_ids=[profiles[0].id]))
    f.write_text("")
    with pytest.raises(ValueError, match="no valid profiles"):
        update_subscription(store, sub.id)
    assert store.config.profiles == profiles
    assert group.profile_ids == [profiles[0].id]


def test_invalid_link_warning_does_not_reveal_credential(tmp_path):
    f = tmp_path / "sub.txt"
    f.write_text("unknown://sensitive-user:sensitive-password@host")
    _, _, errors = import_subscription("S", f.as_uri())
    assert errors == ["link 1: invalid or unsupported share link"]

def test_xray_flat_duplicate_labels_keep_distinct_outbound_identity(tmp_path):
    from dataclasses import replace
    from v2portal.models import Server, RoutingRule, new_id

    path = tmp_path / "refresh.json"
    outbound = {
        "protocol": "vless",
        "settings": {"address": "node.example", "port": 443,
                     "id": "00000000-0000-0000-0000-000000000001",
                     "encryption": "none"},
    }
    distinct = {**outbound, "streamSettings": {"network": "ws"}}
    first = {"remarks": "same label", "outbounds": [outbound]}
    duplicate = {"remarks": "different label", "outbounds": [outbound]}
    other = {"remarks": "same label", "outbounds": [distinct]}
    path.write_text(json.dumps([first, duplicate, other]))
    sub, profiles, errors = import_subscription("fixture", path.as_uri())
    assert not errors and len(profiles) == 2
    assert profiles[0].share_link != profiles[1].share_link

    # Simulate the valid old config from before refresh: two separate IDs
    # referred to one canonical outbound due to provider remark variants.
    store = ConfigStore(tmp_path / "config.json")
    store.load()
    store.add_subscription(sub)
    for profile in profiles:
        store.add_profile(profile)
    old_alias = replace(profiles[0], id=new_id(), name="old alias")
    store.add_profile(old_alias)
    sub.profile_ids.append(old_alias.id)
    group = store.add_group(Group(name="G", profile_ids=[old_alias.id, profiles[0].id]))
    server = store.add_server(Server(name="S", outbound_id=old_alias.id, outbound_type="profile"))
    rule = RoutingRule(target_id=old_alias.id)
    store.config.routing.rules.append(rule)
    store.save()
    store.load()

    refreshed, errors = update_subscription(store, sub.id)
    assert not errors
    assert [p.id for p in refreshed] == [p.id for p in profiles]
    assert store.get_group(group.id).profile_ids == [profiles[0].id]
    assert store.get_server(server.id).outbound_id == profiles[0].id
    assert store.config.routing.rules[0].target_id == profiles[0].id
    store.save()
    store.load()
    assert len(store.config.profiles) == 2
    assert store.get_subscription(sub.id).profile_ids == [p.id for p in profiles]
