import hashing


def test_content_hash_is_deterministic_regardless_of_key_order():
    a = hashing.content_hash({"type": "text", "text": "hello"})
    b = hashing.content_hash({"text": "hello", "type": "text"})
    assert a == b


def test_content_hash_differs_for_different_content():
    a = hashing.content_hash({"type": "text", "text": "hello"})
    b = hashing.content_hash({"type": "text", "text": "goodbye"})
    assert a != b


def test_normalize_message_content_string_form():
    assert hashing.normalize_message_content("hello") == [{"type": "text", "text": "hello"}]


def test_normalize_message_content_list_form_passthrough():
    blocks = [{"type": "text", "text": "hello"}]
    assert hashing.normalize_message_content(blocks) == blocks


def test_string_and_equivalent_block_list_hash_identically():
    # Regression case found against real captured data (session
    # e3a95486, turn1 vs turn2's messages[1]): the same logical message
    # arrives as a plain string in one turn and a single-item block list
    # in another. Both must normalize to the same hash.
    as_string = hashing.normalize_message_content("hello")
    as_list = hashing.normalize_message_content([{"type": "text", "text": "hello"}])
    assert hashing.content_hash(as_string) == hashing.content_hash(as_list)
