"""Heartbeat, presence push, rooms, history and offline private messages over real sockets."""
from contextlib import ExitStack
import json
import time

import pytest

from client.display import describe_push, format_history
from client.private_chat import PrivateChatClient
from common.builders import build_chat_room, build_ping, build_room_join
from common.errors import ErrorCode, LanLinkError
from common.models import MessageType
from tests.integration.test_auth import exchange_error, open_client
from tests.integration.test_concurrency import running, wait_until
from tests.integration.test_private_chat import accounts, async_login, login  # noqa: F401


def next_of(inbox, kind, timeout=3):
    """Next pushed message of `kind`, skipping others (e.g. PRESENCE before a chat)."""
    deadline = time.monotonic() + timeout
    while True:
        message = inbox.get(timeout=max(0.01, deadline - time.monotonic()))
        if message.type == kind:
            return message


def test_ping_pong_measures_rtt_and_works_before_login(accounts):
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        _, transport = open_client(stack, server)
        ping = build_ping()
        transport.send(ping)
        pong = transport.receive()
        assert pong.type == MessageType.PONG and pong.header['ref_request_id'] == ping.header['request_id']
        alice, _ = async_login(stack, server, accounts, 'alice')
        assert 0 <= alice.ping() < 3000


def test_heartbeat_keeps_an_idle_client_connected(accounts):
    with running(credentials=accounts[0], idle_timeout=0.6) as server, ExitStack() as stack:
        _, transport = login(stack, server, accounts, 'alice')
        client = PrivateChatClient(transport, timeout=3, on_message=lambda m: None, heartbeat=0.2)
        stack.callback(client.close)
        login(stack, server, accounts, 'bob')  # no heartbeat: dropped after idle_timeout
        wait_until(lambda: 'bob' not in server.users())
        time.sleep(0.8)
        assert 'alice' in server.users()
        assert client.users()[0]['username'] == 'alice'


def test_presence_is_pushed_only_to_watchers(accounts):
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        alice, alice_inbox = async_login(stack, server, accounts, 'alice')
        charlie, charlie_inbox = async_login(stack, server, accounts, 'charlie')
        assert [u['username'] for u in alice.users(watch=True)] == ['alice', 'charlie']
        bob_socket, _ = login(stack, server, accounts, 'bob')
        joined = next_of(alice_inbox, MessageType.PRESENCE)
        assert (joined.header['username'], joined.header['online']) == ('bob', True)
        assert describe_push(joined, 'alice') == '* bob is online'
        bob_socket.close()
        left = next_of(alice_inbox, MessageType.PRESENCE)
        assert (left.header['username'], left.header['online']) == ('bob', False)
        assert charlie_inbox.empty()  # charlie never asked to watch


def test_room_join_chat_leave_and_disconnect(accounts):
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        alice, alice_inbox = async_login(stack, server, accounts, 'alice')
        bob, bob_inbox = async_login(stack, server, accounts, 'bob')
        charlie, charlie_inbox = async_login(stack, server, accounts, 'charlie')
        assert alice.join_room('dev') == ['alice']
        assert bob.join_room('dev') == ['alice', 'bob']
        pushed = next_of(alice_inbox, MessageType.ROOM_INFO)
        assert json.loads(pushed.payload)['members'] == ['alice', 'bob']
        ack = bob.send_room('dev', 'Xin chào #dev')
        message = next_of(alice_inbox, MessageType.CHAT_ROOM)
        assert message.header['room'] == 'dev' and message.header['sender'] == 'bob'
        assert message.header['message_id'] == ack.header['message_id']
        assert '[bob -> #dev] Xin chào #dev' in describe_push(message, 'alice')
        with pytest.raises(LanLinkError) as error:
            charlie.send_room('dev', 'not a member')
        assert error.value.code == ErrorCode.NOT_IN_ROOM
        with pytest.raises(LanLinkError) as error:
            charlie.leave_room('dev')
        assert error.value.code == ErrorCode.NOT_IN_ROOM
        assert charlie_inbox.empty()
        assert bob.leave_room('dev') == ['alice']
        assert json.loads(next_of(alice_inbox, MessageType.ROOM_INFO).payload)['members'] == ['alice']
        bob.join_room('dev')
        next_of(alice_inbox, MessageType.ROOM_INFO)
        bob.close()  # A disconnect leaves every room.
        assert json.loads(next_of(alice_inbox, MessageType.ROOM_INFO).payload)['members'] == ['alice']
        assert alice.leave_room('dev') == []
        assert not server._rooms and set(server._history) == {None}  # Empty rooms are deleted.


def test_room_chat_requires_join_on_the_wire(accounts):
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        _, alice = login(stack, server, accounts, 'alice')
        exchange_error(alice, build_chat_room('dev', 'hi'), ErrorCode.NOT_IN_ROOM)
        alice.send(build_room_join('dev'))
        assert alice.receive().type == MessageType.ROOM_INFO
        alice.send(build_chat_room('dev', 'hi'))
        assert alice.receive().type == MessageType.CHAT_ACK


def test_history_returns_recent_public_and_room_messages(accounts):
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        alice, _ = async_login(stack, server, accounts, 'alice')
        bob, _ = async_login(stack, server, accounts, 'bob')
        for index in range(55):
            alice.send_public(f'public {index}')
        history = bob.history()
        assert len(history) == 50  # Only the newest HISTORY_SIZE messages are kept.
        assert history[0]['text'] == 'public 5' and history[-1]['text'] == 'public 54'
        assert {item['sender'] for item in history} == {'alice'} and history[-1]['room'] is None
        assert format_history(history, None).splitlines()[0] == 'Recent messages in public chat (50):'
        alice.join_room('dev')
        alice.send_room('dev', 'room only')
        with pytest.raises(LanLinkError) as error:
            bob.history('dev')
        assert error.value.code == ErrorCode.NOT_IN_ROOM
        bob.join_room('dev')
        assert [(m['sender'], m['room'], m['text']) for m in bob.history('dev')] == [('alice', 'dev', 'room only')]


def test_history_drops_oldest_messages_to_fit_the_payload_limit(accounts):
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        alice, _ = async_login(stack, server, accounts, 'alice')
        for index in range(12):
            alice.send_public(f'{index:02d}' + 'x' * 8000)
        history = alice.history()
        assert 0 < len(history) < 12 and history[-1]['text'].startswith('11')


def test_offline_messages_are_queued_and_delivered_in_order_at_login(accounts):
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        alice, _ = async_login(stack, server, accounts, 'alice')
        acks = [alice.send_private('bob', f'while you were away {i}') for i in range(3)]
        assert {ack.header['status'] for ack in acks} == {'queued'}
        bob, bob_inbox = async_login(stack, server, accounts, 'bob')
        received = [next_of(bob_inbox, MessageType.CHAT_PRIVATE) for _ in range(3)]
        assert [m.payload.decode() for m in received] == [f'while you were away {i}' for i in range(3)]
        assert [m.header['message_id'] for m in received] == [a.header['message_id'] for a in acks]
        assert {m.header['sender'] for m in received} == {'alice'}
        assert not server._offline
        assert alice.send_private('bob', 'live').header['status'] == 'accepted'


def test_offline_queue_is_bounded(accounts):
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        alice, _ = async_login(stack, server, accounts, 'alice')
        for index in range(50):
            alice.send_private('dave', f'{index}')
        with pytest.raises(LanLinkError) as error:
            alice.send_private('dave', 'one too many')
        assert error.value.code == ErrorCode.QUEUE_FULL


def test_cli_room_history_ping_and_offline_commands(accounts, monkeypatch, capsys):
    from client.__main__ import main as client_main
    with running(credentials=accounts[0]) as server, ExitStack() as stack:
        bob, _ = async_login(stack, server, accounts, 'bob')
        bob.join_room('dev')
        bob.send_room('dev', 'earlier in dev')
        monkeypatch.setattr('client.__main__.getpass.getpass', lambda prompt: accounts[1]['alice'])
        commands = iter(['/join dev', '/room dev hi from CLI', '/history dev', '/ping', '/msg dave later',
                         '/leave dev', '/join', '/logout'])
        monkeypatch.setattr('client.__main__._read_command', lambda prompt: next(commands))
        assert client_main(['--port', str(server.address[1]), '--username', 'alice']) == 0
        out = capsys.readouterr().out
        assert 'Joined #dev; members: alice, bob' in out
        assert 'Recent messages in #dev (2):' in out and 'bob: earlier in dev' in out
        assert 'alice: hi from CLI' in out
        assert 'PONG in' in out
        assert 'dave is offline; message queued' in out
        assert 'Left #dev; members: bob' in out
        assert 'Commands:' in out  # '/join' without a room prints the help text
