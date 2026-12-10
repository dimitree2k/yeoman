from yeoman_gateway.people.identifiers import ObservedId
from yeoman_gateway.people.knowledge_import import seed_identifiers


def test_seed_identifier_forms():
    assert seed_identifiers("lid", "111@lid") == [ObservedId("wa_lid", "111")]
    assert seed_identifiers("lid", "111") == [ObservedId("wa_lid", "111")]
    assert seed_identifiers("phone_jid", "4915200000001@s.whatsapp.net")[0].value == "4915200000001"
    assert seed_identifiers("phone_jid", "4915200000001")[0].value == "4915200000001"
    assert seed_identifiers("telegram_id", "telegram:42") == [ObservedId("telegram_id", "42")]
    assert seed_identifiers("telegram_id", "42|franky_t") == [
        ObservedId("telegram_id", "42"), ObservedId("telegram_username", "franky_t")]
    assert seed_identifiers("telegram_id", "42|x") == [ObservedId("telegram_id", "42")]
    assert seed_identifiers("telegram_id", "abc") == []
    assert seed_identifiers("telegram_id", "abc|franky_t") == []
    assert seed_identifiers("other", "x") == []
