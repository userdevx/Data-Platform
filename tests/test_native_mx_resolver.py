import socketserver
import threading

import dns.flags
import dns.message
import dns.rcode
import dns.resolver
import dns.rrset

import pytest

from engine.communication.email.native_mx_resolver import (
    MXResolutionError,
    NativeMXResolver,
)


class DNSHandler(socketserver.BaseRequestHandler):

    def handle(self):

        packet, connection = self.request

        query = dns.message.from_wire(packet)

        response = dns.message.make_response(query)

        response.flags |= dns.flags.RA

        question = query.question[0]

        identity = (
            question.name.to_text(),
            question.rdtype,
        )

        self.server.queries.append(identity)

        value = self.server.records.get(identity)

        if isinstance(value, int):
            response.set_rcode(value)

        elif value:
            response.answer.append(
                dns.rrset.from_text(
                    question.name,
                    30,
                    "IN",
                    question.rdtype,
                    *value,
                )
            )

        connection.sendto(
            response.to_wire(),
            self.client_address,
        )


@pytest.fixture
def environment():

    with socketserver.UDPServer(
        ("127.0.0.1", 0),
        DNSHandler,
    ) as server:

        server.records = {}
        server.queries = []

        thread = threading.Thread(
            target=server.serve_forever,
            daemon=True,
        )

        thread.start()

        resolver = dns.resolver.Resolver(
            configure=False
        )

        resolver.nameservers = ["127.0.0.1"]
        resolver.port = server.server_address[1]
        resolver.timeout = 0.5

        try:
            yield (
                NativeMXResolver(
                    resolver=resolver,
                    lifetime=3,
                ),
                server.records,
                server.queries,
            )

        finally:
            server.shutdown()
            thread.join(timeout=5)


MX = dns.rdatatype.MX
A = dns.rdatatype.A
AAAA = dns.rdatatype.AAAA


def test_mx_preference(environment):

    resolver, records, _ = environment

    records[("example.test.", MX)] = [
        "20 mx2.example.test.",
        "10 mx1.example.test.",
    ]

    records[("mx1.example.test.", A)] = ["1.1.1.1"]
    records[("mx2.example.test.", A)] = ["8.8.8.8"]

    routes = resolver.resolve("example.test")

    assert [r.preference for r in routes] == [10, 20]

    assert routes[0].destination.hostname == (
        "mx1.example.test"
    )


def test_implicit_mx(environment):

    resolver, records, _ = environment

    records[("example.test.", A)] = ["1.1.1.1"]

    routes = resolver.resolve("example.test")

    assert len(routes) == 1
    assert routes[0].destination.hostname == "example.test"


def test_ipv6_destination(environment):

    resolver, records, _ = environment

    records[("example.test.", MX)] = [
        "10 mx.example.test."
    ]

    records[("mx.example.test.", AAAA)] = [
        "2606:4700:4700::1111"
    ]

    routes = resolver.resolve("example.test")

    assert routes[0].destination.address == (
        "2606:4700:4700::1111"
    )


def test_null_mx(environment):

    resolver, records, queries = environment

    records[("example.test.", MX)] = ["0 ."]

    with pytest.raises(MXResolutionError) as error:
        resolver.resolve("example.test")

    assert error.value.permanent
    assert error.value.reason == "domain_accepts_no_mail"

    assert queries == [
        ("example.test.", MX)
    ]


def test_nonexistent_domain(environment):

    resolver, records, _ = environment

    records[("example.test.", MX)] = dns.rcode.NXDOMAIN

    with pytest.raises(MXResolutionError) as error:
        resolver.resolve("example.test")

    assert error.value.permanent
    assert error.value.reason == "domain_not_found"


def test_temporary_dns_failure(environment):

    resolver, records, _ = environment

    records[("example.test.", MX)] = dns.rcode.SERVFAIL

    with pytest.raises(MXResolutionError) as error:
        resolver.resolve("example.test")

    assert not error.value.permanent
    assert error.value.reason == "dns_temporary_failure"


def test_private_destinations_rejected(environment):

    resolver, records, _ = environment

    records[("example.test.", A)] = [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
    ]

    records[("example.test.", AAAA)] = ["::1"]

    with pytest.raises(MXResolutionError) as error:
        resolver.resolve("example.test")

    assert error.value.reason == (
        "no_permitted_smtp_destination"
    )


def test_mixed_public_and_private(environment):

    resolver, records, _ = environment

    records[("example.test.", A)] = [
        "127.0.0.1",
        "1.1.1.1",
    ]

    routes = resolver.resolve("example.test")

    assert len(routes) == 1
    assert routes[0].destination.address == "1.1.1.1"


def test_invalid_mixed_null_mx(environment):

    resolver, records, _ = environment

    records[("example.test.", MX)] = [
        "0 .",
        "10 mx.example.test.",
    ]

    with pytest.raises(MXResolutionError) as error:
        resolver.resolve("example.test")

    assert error.value.reason == (
        "invalid_null_mx_configuration"
    )
