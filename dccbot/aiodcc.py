import asyncio
import logging
import socket
import ssl
from asyncio.transports import Transport
from typing import Any

import irc.client
import irc.client_aio
import irc.connection
from jaraco.stream import buffer

log = logging.getLogger(__name__)


class DCCProtocol(irc.client_aio.IrcProtocol):
    """Subclass of IrcProtocol handling DCC connections.

    Handles passive DCC incoming connections via connection_made.
    """

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Handle connection made for passive DCC connections."""
        if self.connection.passive and not self.connection.connected:
            self.connection.transport = transport
            self.connection.connected = True
            peername = transport.get_extra_info("peername")
            if peername and len(peername) >= 2:
                self.connection.peeraddress, self.connection.peerport = peername[0], peername[1]
            else:
                self.connection.peeraddress = None
                self.connection.peerport = None
            log.debug("DCC connection from %s:%s", self.connection.peeraddress, self.connection.peerport)
            self.connection.reactor._handle_event(self.connection, irc.client.Event("dcc_connect", self.connection.peeraddress, None, None))
            if hasattr(self.connection, "server") and self.connection.server:
                self.connection.server.close()
            return

        # For active connections, ensure transport is set if not already
        if not getattr(self.connection, "transport", None):
            self.connection.transport = transport


class NonStrictDecodingLineBuffer(buffer.DecodingLineBuffer):
    """A subclass of DecodingLineBuffer that decodes the line using the replace error handler.

    This class is used by AioDCCConnection to decode the incoming data. It
    decodes the line using the replace error handler, which replaces invalid
    characters with a replacement marker (such as '?').

    Attributes:
        errors (str): The error handler to use when decoding the line.

    """

    errors = "replace"


class NonStrictAioConnection(irc.client_aio.AioConnection):
    """A subclass of AioConnection that uses NonStrictDecodingLineBuffer for incoming data.

    The NonStrictDecodingLineBuffer is a subclass of DecodingLineBuffer that
    decodes the line using the replace error handler. This means that invalid
    characters in the incoming data will be replaced with a replacement marker
    (such as '?') instead of raising an error.
    """

    buffer_class = NonStrictDecodingLineBuffer

    def send_raw(self, string: str) -> None:
        """Send a raw IRC line, marking the connection broken when the write fails."""
        transport = getattr(self, "transport", None)
        if transport is None:
            raise irc.client.ServerNotConnectedError("Not connected.")
        message = self._prep_message(string)
        log.debug("RAW: %s", string)
        try:
            transport.write(message)
        except (OSError, AttributeError, RuntimeError) as exc:
            self.force_disconnect("Connection write failed")
            raise irc.client.ServerNotConnectedError("Not connected.") from exc

    def _close_transport_and_emit_disconnect(self, message: str) -> None:
        """Close the transport and emit disconnect without writing to the peer."""
        if not hasattr(self, "handlers"):
            self.handlers = {}
        transport = getattr(self, "transport", None)
        if transport is not None:
            try:
                transport.close()
            except Exception as exc:
                log.debug("Error closing IRC transport: %s", exc)
        self._handle_event(irc.client.Event("disconnect", getattr(self, "server", ""), "", [message]))

    def disconnect(self, message: str = "") -> None:
        """Hang up the connection, tolerating an already-closing transport."""
        try:
            del self.connected
        except AttributeError:
            return

        try:
            self.quit(message)
        except Exception as exc:
            log.debug("Could not send QUIT before disconnect: %s", exc)
        self._close_transport_and_emit_disconnect(message)

    def force_disconnect(self, message: str = "") -> None:
        """Close a known-broken connection without attempting a final write."""
        try:
            del self.connected
        except AttributeError:
            return
        self._close_transport_and_emit_disconnect(message)


class AioDCCConnection(irc.client.DCCConnection):
    """A subclass of DCCConnection that handles DCC connections with asyncio.

    Attributes:
        reactor: The reactor that created this object.
        buffer_class: The buffer class to use for incoming data.
        passive: Whether this is a passive connection.
        peeraddress: The address of the peer.
        peerport: The port of the peer.

    """

    reactor: "AioReactor"
    buffer_class = NonStrictDecodingLineBuffer

    protocol_class = DCCProtocol
    transport: Transport
    protocol: DCCProtocol
    socket: None
    connected: bool
    peeraddress: str
    peerport: int
    # Optional fast-path callback invoked as raw_handler(dcc, chunk) for
    # every received data chunk, bypassing the irc event machinery.
    raw_handler: Any = None

    async def connect(  # type: ignore
        self, address: str, port: int, connect_factory: irc.connection.AioFactory | None = None, transfer_item: dict | None = None
    ) -> "AioDCCConnection":
        """Connect/reconnect to a DCC peer.

        Args:
            address: The address of the peer.
            port: The port to connect to.
            connect_factory: A callable that takes the event loop and the
              server address, and returns a connection (with a socket interface)
            transfer_item: The transfer item dictionary to set status after connection is established

        Returns:
            The DCCConnection object.

        """
        self.peeraddress = address
        self.peerport = port
        self.handlers = {}
        self.buffer = self.buffer_class()
        self._disconnected = False

        self.connect_factory = connect_factory or irc.connection.AioFactory()
        protocol_instance = self.protocol_class(self, self.reactor.loop)
        try:
            connection = self.connect_factory(protocol_instance, (self.peeraddress, self.peerport))
            transport, protocol = await connection
        except Exception as e:
            log.error("Connection error to %s:%s: %s", self.peeraddress, self.peerport, e)
            if transfer_item:
                transfer_item["error"] = str(e)
                transfer_item["status"] = "error"
            # Fire dcc_disconnect so the transfer is finalized and this
            # connection is removed from the reactor's connection list.
            self.disconnect()
            return self

        self.transport = transport
        self.protocol = protocol

        self.connected = True
        self.reactor._on_connect(self.protocol, self.transport)
        return self

    async def listen(  # type: ignore[reportIncompatibleMethodOverride]
        self,
        addr: str | tuple[str, int] | None = None,
        port: int | tuple[int, int] | list[int] | None = None,
        ipv6: bool = False,
        ssl: ssl.SSLContext | None = None,
    ) -> "AioDCCConnection":
        """Wait for a connection/reconnection from a DCC peer.

        Returns the DCCConnection object.

        The local IP address and port are available as
        self.localaddress and self.localport. After connection from a
        peer, the peer address and port are available as
        self.peeraddress and self.peerport.

        Args:
            addr: Host string or (host, port) tuple to bind to.
                  If a tuple, the port is only used if `port` is None.
            port: Port to listen on. Can be an int, a (min, max) tuple
                  to try a range, or a list of ports to try in order.
                  Overrides the port in `addr` if both are provided.
            ipv6: Use IPv6 if True.
            ssl: SSL context to wrap the listening socket with (for SDCC).

        """
        self.passive = True
        self.connected = False
        self._disconnected = False
        self.handlers = {}
        self.buffer = self.buffer_class()

        def _default_host() -> str:
            try:
                return socket.gethostbyname(socket.gethostname())
            except (OSError, ValueError):
                return "127.0.0.1"

        # Resolve host and default port from addr
        if addr is None:
            host = _default_host()
            addr_port = 0
        elif isinstance(addr, str):
            host = addr
            addr_port = 0
        else:
            host, addr_port = addr

        # port parameter overrides addr port if specified
        if port is None:
            port = addr_port

        def factory() -> DCCProtocol:
            return self.protocol_class(self, self.reactor.loop)

        family = socket.AF_INET6 if ipv6 else socket.AF_INET

        # Build iterable of ports to try
        if isinstance(port, int):
            ports = [port]
        elif isinstance(port, tuple):
            ports = range(port[0], port[1] + 1)
        else:
            ports = port  # assume list/iterable

        last_error = None
        for try_port in ports:
            try:
                self.server = await self.reactor.loop.create_server(factory, host, try_port, family=family, ssl=ssl)
                break
            except OSError as ex:
                last_error = ex
                continue
        else:
            raise irc.client.DCCConnectionError(f"Couldn't bind socket: {last_error}") from last_error

        # Get the actual bound address and port
        socket_obj = self.server.sockets[0]
        sockname = socket_obj.getsockname()
        if sockname and len(sockname) >= 2:
            self.localaddress, self.localport = sockname[0], sockname[1]
            if self.localaddress == "0.0.0.0":  # nosec B104
                self.localaddress = _default_host()
        else:
            self.localaddress = None
            self.localport = None

        return self

    def disconnect(self, message: str = "") -> None:
        """Hang up the connection and close the object.

        Args:
            message: Quit message.

        """
        if getattr(self, "_disconnected", False):
            return
        self._disconnected = True
        self.connected = False

        server = getattr(self, "server", None)
        if server is not None:
            try:
                server.close()
            except Exception as e:
                log.debug("Error closing DCC listener: %s", e)

        transport = getattr(self, "transport", None)
        if transport is not None:
            try:
                transport.close()
            except Exception as e:
                log.debug("Error closing DCC transport: %s", e)

        try:
            self.reactor._handle_event(self, irc.client.Event("dcc_disconnect", self.peeraddress, "", [message]))
        finally:
            # A failing handler must not leave the connection registered.
            self.reactor._remove_connection(self)

    def process_data(self, new_data: bytes) -> None:  # type: ignore
        """Handle incoming data from the `DCCProtocol` connection.

        Args:
            new_data: The data to process.

        """
        if self.dcctype == "chat":
            self.buffer.feed(new_data)

            chunks = list(self.buffer)

            if len(self.buffer) > 2**14:
                # Bad peer! Naughty peer!
                log.info("Received >16k from a peer without a newline; disconnecting.")
                self.disconnect()
                return
        else:
            chunks = [new_data]

        # Fast path for file transfers: deliver the chunk straight to the
        # registered handler, skipping Event creation and the reactor's
        # mutex/sorted dispatch. Per-chunk overhead adds up at high rates.
        raw_handler = getattr(self, "raw_handler", None)
        if raw_handler is not None:
            for chunk in chunks:
                try:
                    raw_handler(self, chunk)
                except Exception:
                    log.exception("Error handling DCC event")
                    self.disconnect()
                    return
            return

        command = "dccmsg"
        prefix = self.peeraddress
        target = None
        for chunk in chunks:
            log.debug("FROM PEER: %s", chunk)
            arguments = [chunk]
            log.debug(
                "command: %s, source: %s, target: %s, arguments: %s",
                command,
                prefix,
                target,
                arguments,
            )
            event = irc.client.Event(command, prefix, target, arguments)
            try:
                self.reactor._handle_event(self, event)
            except Exception:
                # A handler failure must not leave a zombie connection behind.
                log.exception("Error handling DCC event")
                self.disconnect()
                return

    def privmsg(self, text: str) -> None:
        """Send text to DCC peer.

        The text will be padded with a newline if it's a DCC CHAT session.
        """
        if self.dcctype == "chat":
            text += "\n"
        return self.send_bytes(self.encode(text))

    def send_bytes(self, data: bytes) -> None:  # type: ignore[reportIncompatibleMethodOverride]
        """Send data to DCC peer.

        Args:
            data: The data to send.

        """
        try:
            self.transport.write(data)
            log.debug("TO PEER: %r\n", data)
        except (OSError, AttributeError):
            self.disconnect("Connection reset by peer.")


class AioReactor(irc.client_aio.AioReactor):
    """Asynchronous IRC client reactor with DCC support.

    This reactor is used by the IRC client to handle incoming and outgoing
    data. It also provides the ability to create DCC connections.

    Attributes:
        dcc_connection_class: The class to use for creating DCCConnection
            objects. Defaults to AioDCCConnection.

    """

    dcc_connection_class = AioDCCConnection

    def dcc(self, dcctype: str = "chat") -> AioDCCConnection:
        """Create a and return a DCCConnection object.

        Args:
            dcctype (str): The type of DCC connection to create. Defaults to
                "chat". If "chat", incoming data will be split in
                newline-separated chunks. If "raw", incoming data is not
                touched.

        Returns:
            dccbot.aiodcc.AioDCCConnection: The created DCCConnection object.

        """
        with self.mutex:
            conn = self.dcc_connection_class(self, dcctype)
            self.connections.append(conn)
        return conn
