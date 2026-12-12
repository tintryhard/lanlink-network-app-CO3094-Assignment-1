"""Bounded TCP server (optionally TLS): authentication, chat routing and file transfer.

A UDP socket on the same port number answers DISCOVER so clients can find the server.
"""
from collections import deque
from dataclasses import asdict, replace
import errno
import ipaddress
import math
import socket
import ssl
import sys
import threading
import time
from uuid import uuid4

from common.errors import ErrorCode, ProtocolError, user_message
from common.handshake import accept_hello
from common.models import (ConnectionState, Message, MessageType, TransferStatus, UserInfo,
                           check_transition, is_terminal)
from common.protocol import Direction
from common.builders import (build_auth_ok, build_chat_ack, build_error, build_history, build_message,
                             build_pong, build_presence, build_room_info, build_user_list)
from common.transport import SocketTransport
from server.auth import CredentialStore
from server.discovery import answer_discovery
from server.sessions import Connection, TransferSession, UserSession


# Messages relayed unchanged between the two parties of an accepted transfer.
FILE_CONTENT_TYPES = {MessageType.FILE_CHUNK, MessageType.FILE_END,
                      MessageType.FILE_RESULT, MessageType.FILE_CANCEL}
# How long a route waits for the recipient's AUTH_OK to be sent. Kept well below
# the client's 5s request timeout so the sender always gets its ACK or ERROR.
AUTH_READY_WAIT_S = 1.0
# Longest a worker blocks in recv() before checking whether it was told to stop.
# Needed on Windows, where shutdown() from another thread does not wake recv().
WORKER_WAKEUP_S = 0.5
HISTORY_SIZE = 50          # recent messages kept per channel (public, each room); memory only
OFFLINE_QUEUE_SIZE = 50    # private messages kept for one offline account
MAX_ROOMS_PER_USER = 16
# Types the message loop answers; any other type gets one ERROR and the connection closes.
HANDLED_TYPES = {MessageType.AUTH, MessageType.USER_LIST, MessageType.LOGOUT, MessageType.PING,
                 MessageType.CHAT_PRIVATE, MessageType.CHAT_PUBLIC, MessageType.CHAT_ROOM,
                 MessageType.ROOM_JOIN, MessageType.ROOM_LEAVE, MessageType.HISTORY,
                 MessageType.FILE_OFFER, MessageType.FILE_ACCEPT, MessageType.FILE_REJECT,
                 *FILE_CONTENT_TYPES}  # * unpacks that set into this one


class TCPServer:
    """Thread-per-client server. One lock (_lock) guards the registries:

    _connections (connection_id -> Connection), _users (username -> UserSession),
    _transfers (transfer_id -> TransferSession), _rooms (room -> member names),
    _history (None for public or a room -> recent messages) and _offline
    (username -> queued CHAT_PRIVATE). Socket I/O never runs while _lock is held,
    so one slow client cannot block the others.
    """
    def __init__(self, host: str = '127.0.0.1', port: int = 5000, *, max_clients: int = 64,
                 handshake_timeout: float = 5.0, idle_timeout: float = 45.0,
                 credentials: CredentialStore | None = None,
                 transfer_timeout: float = 60.0, tls: ssl.SSLContext | None = None) -> None:
        """Check the options, bind the TCP listener and the UDP discovery socket.

        Plaintext (tls=None) is only allowed on a loopback address. Threads are
        started later by serve_forever().
        """
        if type(max_clients) is not int or max_clients < 1:
            raise ValueError('max_clients must be a positive integer')
        if any(not math.isfinite(value) or value <= 0
               for value in (handshake_timeout, idle_timeout, transfer_timeout)):
            raise ValueError('timeouts must be positive and finite')
        address = socket.gethostbyname(host)
        if tls is None and not ipaddress.ip_address(address).is_loopback:
            raise ValueError('A plaintext server requires a loopback bind; use TLS on a LAN')
        self.tls = tls
        self.credentials = credentials
        self._users: dict[str, UserSession] = {}
        self.handshake_timeout = handshake_timeout
        self.idle_timeout = idle_timeout
        self.transfer_timeout = transfer_timeout
        self._transfers: dict[str, TransferSession] = {}
        self.max_clients = max_clients
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._connections: dict[str, Connection] = {}
        self._rooms: dict[str, set[str]] = {}
        self._history: dict[str | None, deque] = {None: deque(maxlen=HISTORY_SIZE)}
        self._offline: dict[str, list[Message]] = {}
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._listener.bind((address, port))
            self._listener.listen(max_clients)
            self._listener.settimeout(0.1)
            self.address = self._listener.getsockname()
        except BaseException:
            self._listener.close()
            raise
        # Discovery is optional: None means the server runs without it.
        self._discovery = self._open_discovery(address, self.address[1])
        self._discovery_thread: threading.Thread | None = None
        if self._discovery is not None:
            self._discovery_thread = threading.Thread(
                target=answer_discovery, args=(self._discovery, self._stopping, self.address[1], tls is not None),
                name='lanlink-discovery', daemon=True)  # daemon: never keeps the process alive

    @staticmethod
    def _open_discovery(address: str, port: int) -> socket.socket | None:
        """Bind the UDP discovery socket on the TCP port number, or return None.

        0.0.0.0 also receives broadcasts. Windows may reserve a UDP port range that
        covers a free TCP port (WinError 10013), so a failed bind must not stop the
        TCP server from starting.
        """
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            udp.bind((address, port))
            udp.settimeout(0.1)  # wake up to notice shutdown
            return udp
        except OSError as error:
            udp.close()
            if not isinstance(error, PermissionError) and error.errno not in (errno.EADDRINUSE, 10048):
                raise
            print(f'Discovery disabled: cannot bind UDP port {port} ({error}).',
                  file=sys.stderr, flush=True)
            return None

    # --- Registry snapshots (copies, so callers never touch live records) ---

    def connections(self) -> dict[str, Connection]:
        """Return copies of records under the registry lock."""
        with self._lock:
            return {key: replace(value, transfer_ids=set(value.transfer_ids))
                    for key, value in self._connections.items()}

    def users(self) -> dict[str, UserSession]:
        """Snapshot of authenticated sessions; credential data is never included."""
        with self._lock:
            return dict(self._users)

    def transfers(self) -> dict[str, TransferSession]:
        """Snapshots of active negotiation sessions (no file contents)."""
        with self._lock:
            return {key: replace(value) for key, value in self._transfers.items()}

    # --- Connection lifecycle: accept, handshake, message loop ---

    def serve_forever(self) -> None:
        """Accept clients until shutdown(); each one gets its own worker thread (_serve_client)."""
        if self._discovery_thread is not None:
            self._discovery_thread.start()
        try:
            while not self._stopping.is_set():
                try:
                    connection, _ = self._listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stopping.is_set():
                        break
                    raise
                with self._lock:
                    if self._stopping.is_set() or len(self._connections) >= self.max_clients:
                        connection.close()
                        continue
                    key = uuid4().hex
                    worker = threading.Thread(target=self._serve_client, args=(key, connection),
                                              name=f'lanlink-{key}')
                    self._connections[key] = Connection(key, connection, worker)
                    try:
                        worker.start()
                    except BaseException:
                        self._connections.pop(key)
                        connection.close()
                        raise
        finally:
            self.shutdown()

    def _serve_client(self, key: str, connection: socket.socket) -> None:
        """Worker thread for one connection: HELLO, then the message loop, then cleanup.

        On exit it removes the user, fails this connection's transfers and
        unregisters the connection.
        """
        try:
            if self.tls is not None:
                # Handshake here, not in serve_forever, so a slow client never blocks accept().
                connection.settimeout(self.handshake_timeout)
                try:
                    connection = self.tls.wrap_socket(connection, server_side=True)
                except BaseException:
                    connection.close()
                    raise
                with self._lock:
                    self._connections[key].socket = connection  # what shutdown() interrupts
            with connection:
                transport = SocketTransport(connection, direction=Direction.CLIENT_TO_SERVER)
                with self._lock:
                    self._connections[key].transport = transport
                transport.read_deadline = time.monotonic() + self.handshake_timeout
                connection.settimeout(self.handshake_timeout)
                try:
                    accept_hello(transport)
                except ProtocolError:
                    # A valid message in the wrong phase can receive an ERROR.
                    # Corrupt framing is closed without trying to resynchronise.
                    if transport.decoder.at_clean_boundary():
                        transport.send(build_error(ErrorCode.INVALID_FIELD, 'Expected HELLO before authentication'))
                    raise
                with self._lock:
                    if not self._stopping.is_set():
                        self._connections[key].state = ConnectionState.HELLO_ACCEPTED
                transport.read_deadline = None
                connection.settimeout(self.idle_timeout)
                self._dispatch_client_messages(key, connection, transport)
        except (OSError, EOFError, ProtocolError):
            # A peer failure affects only this connection.
            pass
        finally:
            left = None
            with self._lock:
                for username, session in list(self._users.items()):
                    if session.connection_id == key:
                        del self._users[username]
                        left = username
                record = self._connections.get(key)
                if record is not None:
                    record.state = ConnectionState.CLOSED
                    record.auth_ready.set()  # Release any route waiting for AUTH_OK.
                rooms = [room for room, members in self._rooms.items() if left in members]
            try:
                self._fail_transfers_of(key, ErrorCode.CONNECTION_LOST)
                if left is not None:
                    for room in rooms:
                        self._update_room(left, room, join=False)
                    self._deliver(self._watchers(left), build_presence(left, False))
            finally:
                # Keep the worker registered until its notifications finish so
                # shutdown can still interrupt I/O and join it.
                with self._lock:
                    self._connections.pop(key, None)

    def _dispatch_client_messages(self, key: str, connection: socket.socket,
                                   transport: SocketTransport) -> None:
        """Handle one client's messages in order until LOGOUT, disconnect or a fatal error.

        Each request either gets its normal reply or one ERROR with ref_request_id.
        """
        username = None
        failures = 0
        while not self._stopping.is_set():
            # Bound a whole request, even if a peer sends bytes slowly.
            message = self._receive_until_deadline(key, transport)
            connection.settimeout(self.idle_timeout)
            if message is None:
                return
            code = None
            if message.type == MessageType.PING:
                # Heartbeat: any message resets the idle timer; PONG lets the client measure RTT.
                transport.send(build_pong(message.header['request_id']))
                continue
            if message.type == MessageType.AUTH:
                if username is not None:
                    code = ErrorCode.ALREADY_LOGGED_IN
                elif (self.credentials is None or
                      not self.credentials.verify(message.header['username'], message.payload)):
                    code = ErrorCode.AUTH_FAILED
                    failures += 1
                else:
                    candidate = message.header['username']
                    ip, port = connection.getpeername()
                    # Check-and-insert must be one atomic operation. No I/O/hash under lock.
                    with self._lock:
                        if self._stopping.is_set():
                            return
                        if candidate in self._users:
                            code = ErrorCode.ALREADY_LOGGED_IN
                        else:
                            self._users[candidate] = UserSession(candidate, key, ip, port)
                            self._connections[key].state = ConnectionState.AUTHENTICATED
                            username = candidate
                    if code is None:
                        transport.send(build_auth_ok(message.header['request_id'], username))
                        with self._lock:
                            queued = self._offline.pop(username, [])
                        # Private messages sent while this user was offline; before
                        # auth_ready, so newer live messages cannot overtake them.
                        for item in queued:
                            transport.send(item)
                        with self._lock:
                            self._connections[key].auth_ready.set()
                        self._deliver(self._watchers(username), build_presence(username, True))
                        continue
            elif username is None:
                code = ErrorCode.NOT_AUTHENTICATED
            elif message.type == MessageType.USER_LIST:
                with self._lock:
                    if message.header.get('watch'):
                        self._connections[key].watch_presence = True
                    users = [asdict(UserInfo(s.username, s.online, s.ip, s.port))
                             for s in sorted(self._users.values(), key=lambda s: s.username)]
                transport.send(build_user_list(users, ref_request_id=message.header['request_id']))
                continue
            elif message.type in {MessageType.ROOM_JOIN, MessageType.ROOM_LEAVE}:
                code = self._update_room(username, message.header['room'],
                                         join=message.type == MessageType.ROOM_JOIN,
                                         transport=transport, request=message)
                if code is None:
                    continue
            elif message.type == MessageType.CHAT_ROOM:
                code = self._route_room(username, message, transport)
                if code is None:
                    continue
            elif message.type == MessageType.HISTORY:
                code = self._send_history(username, message, transport)
                if code is None:
                    continue
            elif message.type == MessageType.CHAT_PRIVATE:
                code = self._route_private(username, message, transport)
                if code is None:
                    continue
            elif message.type == MessageType.CHAT_PUBLIC:
                self._route_public(username, message, transport)
                continue
            elif message.type in {MessageType.FILE_OFFER, MessageType.FILE_ACCEPT, MessageType.FILE_REJECT}:
                code = self._negotiate_file_transfer(key, username, message)
                if code is None:
                    continue
            elif message.type in FILE_CONTENT_TYPES:
                code = self._relay_file_content(key, message)
                if code is None:
                    continue
            elif message.type == MessageType.LOGOUT:
                return
            else:
                code = ErrorCode.INVALID_FIELD
            transport.send(build_error(code, user_message(code),
                                       ref_request_id=message.header['request_id'],
                                       transfer_id=message.header.get('transfer_id')))
            # Close after 3 failed logins, or after a type the loop does not handle.
            if failures >= 3 or message.type not in HANDLED_TYPES:
                return

    def _receive_until_deadline(self, key: str, transport: SocketTransport) -> Message | None:
        """Receive the next message, waking up early to expire this client's transfers.

        FrameDecoder keeps partial reads across these timer wakeups. At least the
        worker that created/accepted a transfer observes its new deadline.
        """
        idle_deadline = time.monotonic() + self.idle_timeout
        while True:
            self._fail_transfers_of(key, ErrorCode.TIMEOUT, expired_only=True)
            with self._lock:
                deadlines = [s.deadline for s in self._transfers.values()
                             if key in (s.sender_id, s.recipient_id)]
            transport.read_deadline = min([idle_deadline, time.monotonic() + WORKER_WAKEUP_S] + deadlines)
            try:
                return transport.receive()
            except socket.timeout:
                with self._lock:
                    record = self._connections.get(key)
                    closing = (self._stopping.is_set() or record is None
                               or record.state == ConnectionState.CLOSING)
                if closing:
                    # Another thread aborted this connection (see _abort_connection).
                    return None
                self._fail_transfers_of(key, ErrorCode.TIMEOUT, expired_only=True)
                if time.monotonic() >= idle_deadline:
                    with self._lock:
                        busy = any(key in (s.sender_id, s.recipient_id)
                                   for s in self._transfers.values())
                    if not busy:
                        raise
                    # A receiver only gets chunks and sends nothing until FILE_RESULT;
                    # a live transfer counts as activity (stalled ones expire above).
                    idle_deadline = time.monotonic() + self.idle_timeout

    def _send_to_connection(self, key: str, message: Message) -> bool:
        """Send a message to a connected, authenticated client; return False on failure.

        A failed write shuts that socket down, because a partial frame breaks the stream.
        """
        with self._lock:
            target = self._connections.get(key)
        if target is None or not target.auth_ready.wait(AUTH_READY_WAIT_S):
            return False
        with self._lock:
            if self._stopping.is_set() or target.state != ConnectionState.AUTHENTICATED:
                return False
        try:
            target.transport.send(message)
            return True
        except OSError:
            self._abort_connection(target)
            return False

    def _abort_connection(self, target: Connection) -> None:
        """Drop a peer whose stream a failed write may have left with a partial frame.

        Marking it CLOSING stops further sends to it and tells its worker to exit
        at its next wakeup; shutdown() also wakes that worker at once on Linux.
        """
        with self._lock:
            if target.state != ConnectionState.CLOSED:
                target.state = ConnectionState.CLOSING
        try:
            target.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    # --- File transfer: negotiation, relay and failure ---

    def _fail_transfer_and_notify(self, session: TransferSession, code: ErrorCode) -> None:
        """Mark the transfer FAILED, remove it and send ERROR(code) to both parties.

        The caller holds session.lock; the registry lock is never held during I/O.
        """
        transfer_id = session.offer.header['transfer_id']
        with self._lock:
            if self._transfers.get(transfer_id) is not session:
                return
            check_transition(session.status, TransferStatus.FAILED)
            session.status = TransferStatus.FAILED
            del self._transfers[transfer_id]
        error = build_error(code, user_message(code), transfer_id=transfer_id)
        for key in (session.sender_id, session.recipient_id):
            self._send_to_connection(key, error)

    def _fail_transfers_of(self, key: str, code: ErrorCode, *, expired_only: bool = False) -> None:
        """Fail the transfers this connection takes part in (only expired ones if asked)."""
        with self._lock:
            sessions = [s for s in self._transfers.values()
                        if key in (s.sender_id, s.recipient_id) and
                        (not expired_only or s.deadline <= time.monotonic())]
        for session in sessions:
            # Never acquire a session lock while holding the registry lock.
            with session.lock:
                if not expired_only or session.deadline <= time.monotonic():
                    self._fail_transfer_and_notify(session, code)

    def _negotiate_file_transfer(self, key: str, username: str, message: Message) -> ErrorCode | None:
        """Handle FILE_OFFER, FILE_ACCEPT and FILE_REJECT.

        An offer creates an OFFERED session and is forwarded to the recipient. A
        decision from the recipient moves it to ACCEPTED or REJECTED and is sent to
        the sender, then echoed back to the recipient.
        """
        transfer_id = message.header['transfer_id']
        if message.type == MessageType.FILE_OFFER:
            with self._lock:
                recipient = self._users.get(message.header['recipient'])
                target = self._connections.get(recipient.connection_id) if recipient else None
            if target is None:
                return ErrorCode.RECIPIENT_OFFLINE
            if target.connection_id == key:
                return ErrorCode.INVALID_FIELD
            if not target.auth_ready.wait(AUTH_READY_WAIT_S):
                return ErrorCode.CONNECTION_LOST

            session = TransferSession(message, key, target.connection_id,
                                      time.monotonic() + self.transfer_timeout)
            with session.lock:
                with self._lock:
                    if (self._stopping.is_set() or self._users.get(recipient.username) != recipient or
                            target.state != ConnectionState.AUTHENTICATED):
                        return ErrorCode.RECIPIENT_OFFLINE
                    if (transfer_id in self._transfers or
                            any(transfer_id in c.transfer_ids for c in self._connections.values())):
                        return ErrorCode.TRANSFER_STATE
                    # Bound live sessions and replay tombstones for each connection.
                    owner = self._connections[key]
                    if len(owner.transfer_ids) >= 64:
                        return ErrorCode.QUEUE_FULL
                    # Register in both places: the live transfers and this owner's ID history.
                    owner.transfer_ids.add(transfer_id)
                    self._transfers[transfer_id] = session
                header = dict(message.header)
                header.pop('type')
                forwarded = build_message(MessageType.FILE_OFFER, **dict(header, sender=username))
                if not self._send_to_connection(target.connection_id, forwarded):
                    self._fail_transfer_and_notify(session, ErrorCode.CONNECTION_LOST)
            return None
        with self._lock:
            session = self._transfers.get(transfer_id)
        if session is None:
            return ErrorCode.TRANSFER_UNKNOWN
        with session.lock:
            with self._lock:
                if self._transfers.get(transfer_id) is not session:
                    return ErrorCode.TRANSFER_UNKNOWN
                if session.recipient_id != key:
                    return ErrorCode.TRANSFER_STATE
                if session.status != TransferStatus.OFFERED:
                    return ErrorCode.TRANSFER_STATE
                expired = session.deadline <= time.monotonic()
                if not expired:
                    status = (TransferStatus.ACCEPTED if message.type == MessageType.FILE_ACCEPT
                              else TransferStatus.REJECTED)
                    check_transition(session.status, status)
                    session.status = status
                    session.deadline = time.monotonic() + self.transfer_timeout
                    if status == TransferStatus.REJECTED:
                        del self._transfers[transfer_id]
            if expired:
                self._fail_transfer_and_notify(session, ErrorCode.TIMEOUT)
                return ErrorCode.TRANSFER_UNKNOWN

            # Notify the sender first. Echo the decision to the recipient only
            # after forwarding succeeds; this is negotiation, never completion.
            if not self._send_to_connection(session.sender_id, message):
                if status == TransferStatus.ACCEPTED:
                    self._fail_transfer_and_notify(session, ErrorCode.CONNECTION_LOST)
                else:
                    self._send_to_connection(key, build_error(ErrorCode.CONNECTION_LOST,
                                          user_message(ErrorCode.CONNECTION_LOST), transfer_id=transfer_id))
            elif not self._send_to_connection(key, message) and status == TransferStatus.ACCEPTED:
                self._fail_transfer_and_notify(session, ErrorCode.CONNECTION_LOST)
        return None

    @staticmethod
    def _status_after_message(session: TransferSession, key: str, message: Message) -> TransferStatus | None:
        """New transfer state after this message, or None if this party may not send it now."""
        status, kind = session.status, message.type
        from_sender, from_recipient = key == session.sender_id, key == session.recipient_id
        if kind == MessageType.FILE_CANCEL and (from_sender or from_recipient):
            return TransferStatus.CANCELLED
        if from_sender and status in {TransferStatus.ACCEPTED, TransferStatus.TRANSFERRING}:
            if kind == MessageType.FILE_CHUNK:
                return TransferStatus.TRANSFERRING
            if kind == MessageType.FILE_END:
                return TransferStatus.VERIFYING
        if from_recipient and kind == MessageType.FILE_RESULT and status != TransferStatus.OFFERED:
            # A failed result may come early (e.g. bad chunk); success only after FILE_END.
            if not message.header['ok']:
                return TransferStatus.FAILED
            if status == TransferStatus.VERIFYING:
                return TransferStatus.COMPLETED
        return None

    def _relay_file_content(self, key: str, message: Message) -> ErrorCode | None:
        """Forward FILE_CHUNK/END/RESULT/CANCEL to the other party of the transfer.

        The server only checks who may send what and when; the receiving client
        checks sequence numbers, sizes and the SHA-256 digest.
        """
        transfer_id = message.header['transfer_id']
        with self._lock:
            session = self._transfers.get(transfer_id)
        if session is None:
            return ErrorCode.TRANSFER_UNKNOWN
        with session.lock:
            with self._lock:
                if self._transfers.get(transfer_id) is not session:
                    return ErrorCode.TRANSFER_UNKNOWN
                status = self._status_after_message(session, key, message)
                if status is None:
                    return ErrorCode.TRANSFER_STATE
                session.status = status
                session.deadline = time.monotonic() + self.transfer_timeout  # activity resets the timer
                finished = is_terminal(status)
                if finished:
                    del self._transfers[transfer_id]
            peer = session.recipient_id if key == session.sender_id else session.sender_id
            if not self._send_to_connection(peer, message) and not finished:
                self._fail_transfer_and_notify(session, ErrorCode.CONNECTION_LOST)
        return None

    # --- Chat routing ---

    def _deliver(self, sessions: list[UserSession], message: Message) -> None:
        """Best-effort send of one message to each session that is still logged in."""
        for session in sessions:
            with self._lock:
                target = self._connections.get(session.connection_id)
            if target is None or not target.auth_ready.wait(AUTH_READY_WAIT_S):
                continue
            # Recheck after waiting; never send to a replacement login or a
            # session removed by disconnect/shutdown.
            with self._lock:
                if (self._stopping.is_set() or self._users.get(session.username) != session or
                        self._connections.get(session.connection_id) is not target or
                        target.state != ConnectionState.AUTHENTICATED):
                    continue
            try:
                target.transport.send(message)
            except OSError:
                # A failed/partial write invalidates only this recipient stream.
                self._abort_connection(target)

    def _watchers(self, username: str) -> list[UserSession]:
        """Sessions (other than `username`) that asked for PRESENCE pushes."""
        with self._lock:
            return [s for s in self._users.values() if s.username != username and
                    getattr(self._connections.get(s.connection_id), 'watch_presence', False)]

    @staticmethod
    def _stamp() -> tuple[str, int]:
        """A new message_id and the current time in ms, set by the server on every chat."""
        return uuid4().hex, int(time.time() * 1000)

    def _route_public(self, username: str, message: Message,
                      sender_transport: SocketTransport) -> None:
        """Forward a public chat to every other online user, then ACK the sender."""
        message_id, timestamp_ms = self._stamp()
        with self._lock:
            targets = [s for s in self._users.values() if s.online and s.username != username]
            self._history[None].append({'sender': username, 'room': None, 'timestamp_ms': timestamp_ms,
                                        'text': message.payload.decode('utf-8')})
        forwarded = build_message(MessageType.CHAT_PUBLIC, message.payload,
                                  sender=username, message_id=message_id, timestamp_ms=timestamp_ms)
        self._deliver(targets, forwarded)
        # Best-effort acceptance even with zero recipients or partial/all write
        # failures. The existing ACK schema carries no delivery count/receipt.
        sender_transport.send(build_chat_ack(message.header['request_id'], message_id, timestamp_ms))

    def _update_room(self, username: str, room: str, *, join: bool,
                     transport: SocketTransport | None = None, request: Message | None = None) -> ErrorCode | None:
        """Join or leave a room, reply ROOM_INFO to the requester and push it to the other members.

        A room is created by its first join and deleted (with its history) by its last leave.
        """
        with self._lock:
            members = self._rooms.get(room, set())
            if join and username not in members:
                if sum(username in m for m in self._rooms.values()) >= MAX_ROOMS_PER_USER:
                    return ErrorCode.QUEUE_FULL
                self._rooms[room] = members | {username}
                self._history.setdefault(room, deque(maxlen=HISTORY_SIZE))
            elif not join:
                if username not in members:
                    return ErrorCode.NOT_IN_ROOM
                if members == {username}:
                    del self._rooms[room]
                    del self._history[room]
                else:
                    self._rooms[room] = members - {username}
            current = sorted(self._rooms.get(room, ()))
            others = [self._users[name] for name in current if name != username and name in self._users]
        if transport is not None:
            transport.send(build_room_info(room, current, ref_request_id=request.header['request_id']))
        self._deliver(others, build_room_info(room, current))
        return None

    def _route_room(self, username: str, message: Message,
                    sender_transport: SocketTransport) -> ErrorCode | None:
        """Forward a room chat to the other members, then ACK the sender."""
        room = message.header['room']
        message_id, timestamp_ms = self._stamp()
        with self._lock:
            members = self._rooms.get(room, set())
            if username not in members:
                return ErrorCode.NOT_IN_ROOM
            targets = [self._users[name] for name in members if name != username and name in self._users]
            self._history[room].append({'sender': username, 'room': room, 'timestamp_ms': timestamp_ms,
                                        'text': message.payload.decode('utf-8')})
        forwarded = build_message(MessageType.CHAT_ROOM, message.payload, room=room, sender=username,
                                  message_id=message_id, timestamp_ms=timestamp_ms)
        self._deliver(targets, forwarded)
        sender_transport.send(build_chat_ack(message.header['request_id'], message_id, timestamp_ms))
        return None

    def _send_history(self, username: str, message: Message,
                      transport: SocketTransport) -> ErrorCode | None:
        """Reply with the recent public (or room) messages, oldest first, newest kept if too big."""
        room = message.header.get('room')
        with self._lock:
            if room is not None and username not in self._rooms.get(room, ()):
                return ErrorCode.NOT_IN_ROOM
            entries = list(self._history[room])
        while True:
            try:
                reply = build_history(room, entries, ref_request_id=message.header['request_id'])
                break
            except ProtocolError:
                if not entries:
                    raise
                entries = entries[1:]  # Over the payload limit: drop the oldest message.
        transport.send(reply)
        return None

    def _route_private(self, username: str, message: Message,
                       sender_transport: SocketTransport) -> ErrorCode | None:
        """Forward a private chat to its recipient, then ACK the sender.

        A known account that is offline gets the message at its next login (ACK status "queued").
        """
        recipient = message.header['recipient']
        message_id, timestamp_ms = self._stamp()
        queued = False
        with self._lock:
            session = self._users.get(recipient)
            target = self._connections.get(session.connection_id) if session else None
            if session is None and self.credentials is not None and self.credentials.has_user(recipient):
                # Checked and queued under one lock, so a concurrent login drains it.
                inbox = self._offline.setdefault(recipient, [])
                if len(inbox) >= OFFLINE_QUEUE_SIZE:
                    return ErrorCode.QUEUE_FULL
                inbox.append(build_message(MessageType.CHAT_PRIVATE, message.payload, recipient=recipient,
                                           sender=username, message_id=message_id, timestamp_ms=timestamp_ms))
                queued = True
        if queued:
            sender_transport.send(build_chat_ack(message.header['request_id'], message_id, timestamp_ms, 'queued'))
            return None
        if target is None:
            # No active session and no such account (or the session is closing).
            return ErrorCode.RECIPIENT_OFFLINE
        # Never send unsolicited chat before the target's AUTH_OK. Also released
        # by worker cleanup if its authentication reply could not be sent.
        if not target.auth_ready.wait(AUTH_READY_WAIT_S):
            return ErrorCode.CONNECTION_LOST
        with self._lock:
            if (self._stopping.is_set() or self._users.get(recipient) != session or
                    self._connections.get(session.connection_id) is not target or
                    target.state != ConnectionState.AUTHENTICATED):
                return ErrorCode.RECIPIENT_OFFLINE
        forwarded = build_message(MessageType.CHAT_PRIVATE, message.payload,
                                  recipient=recipient, sender=username,
                                  message_id=message_id, timestamp_ms=timestamp_ms)
        try:
            # Exactly the same transport/write lock used for this peer's replies.
            target.transport.send(forwarded)
        except OSError:
            # A partially written frame makes the recipient stream unusable.
            self._abort_connection(target)
            return ErrorCode.CONNECTION_LOST
        # Acceptance is not a recipient read receipt (nor durable delivery).
        sender_transport.send(build_chat_ack(message.header['request_id'], message_id, timestamp_ms))
        return None

    # --- Shutdown ---

    def shutdown(self) -> None:
        """Stop admissions, interrupt blocked I/O and join all registered workers."""
        with self._lock:
            self._stopping.set()
            records = list(self._connections.values())
            for record in records:
                record.state = ConnectionState.CLOSING
        try:
            self._listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._listener.close()
        if self._discovery is not None:
            self._discovery.close()
        # ident is None until start(); join() on a never-started thread raises.
        if (self._discovery_thread is not None
                and self._discovery_thread.ident is not None
                and self._discovery_thread is not threading.current_thread()):
            self._discovery_thread.join()
        for record in records:
            try:
                record.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for record in records:
            if record.worker is not threading.current_thread():
                record.worker.join()
        with self._lock:
            self._transfers.clear()
