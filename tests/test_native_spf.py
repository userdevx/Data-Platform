"""Real DNS integration tests for native SPF."""

import socketserver
import threading

import dns.name
import dns.rcode
import dns.rdatatype
import dns.resolver
import pytest

from test_native_mx_resolver import DNSHandler

from engine.communication.email.native_spf import (
    NativeSPFEvaluator,
)


TXT = dns.rdatatype.TXT
A = dns.rdatatype.A
AAAA = dns.rdatatype.AAAA
MX = dns.rdatatype.MX
PTR = dns.rdatatype.PTR

DOMAIN = "sender.example.test."
CLIENT = "192.0.2.10"


def txt(value):

    return " ".join(
        '"' + value[index:index + 200] + '"'
        for index in range(0, len(value), 200)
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

        evaluator = NativeSPFEvaluator(
            receiver="mail.dataworc.com",
            resolver=resolver,
            lifetime=3,
        )

        try:

            yield (
                evaluator,
                server.records,
                server.queries,
            )

        finally:
            server.shutdown()
            thread.join(timeout=5)


def evaluate(
    evaluator,
    *,
    ip=CLIENT,
    sender="alice@sender.example.test",
    helo="mx.sender.example.test",
):

    return evaluator.evaluate(
        client_ip=ip,
        mail_from=sender,
        helo=helo,
    )


@pytest.mark.parametrize(
    "record,expected",
    [
        ("v=spf1 ip4:192.0.2.0/24 -all", "pass"),
        ("v=spf1 ip4:198.51.100.0/24 -all", "fail"),
        ("v=spf1 ~all", "softfail"),
        ("v=spf1 ?all", "neutral"),
        ("v=spf1 -all", "fail"),
        ("v=spf1 invalidmechanism -all", "permerror"),
    ],
)
def test_spf_policy(environment, record, expected):

    evaluator, records, queries = environment

    records[(DOMAIN, TXT)] = [txt(record)]

    result = evaluate(evaluator)

    assert result.status == expected
    assert result.identity == "mailfrom"
    assert result.domain == "sender.example.test"
    assert (DOMAIN, TXT) in queries


def test_no_spf_record(environment):

    evaluator, _, queries = environment

    assert evaluate(evaluator).status == "none"
    assert (DOMAIN, TXT) in queries


def test_duplicate_spf_records(environment):

    evaluator, records, _ = environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 -all"),
        txt("v=spf1 ~all"),
    ]

    assert evaluate(evaluator).status == "permerror"


def test_temporary_dns_failure(environment):

    evaluator, records, _ = environment

    records[(DOMAIN, TXT)] = dns.rcode.SERVFAIL

    assert evaluate(evaluator).status == "temperror"


def test_ipv6_network(environment):

    evaluator, records, _ = environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 ip6:2001:db8::/32 -all")
    ]

    assert evaluate(
        evaluator,
        ip="2001:db8::10",
    ).status == "pass"


@pytest.mark.parametrize(
    "ip,record_type",
    [
        (CLIENT, A),
        ("2001:db8::10", AAAA),
    ],
)
def test_address_mechanism(
    environment, ip, record_type
):

    evaluator, records, queries = environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 a -all")
    ]

    records[(DOMAIN, record_type)] = [ip]

    assert evaluate(
        evaluator, ip=ip
    ).status == "pass"

    assert (DOMAIN, record_type) in queries


def test_mx_mechanism(environment):

    evaluator, records, queries = environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 mx -all")
    ]

    records[(DOMAIN, MX)] = [
        "10 mail.sender.example.test."
    ]

    records[
        ("mail.sender.example.test.", A)
    ] = [CLIENT]

    assert evaluate(evaluator).status == "pass"
    assert (DOMAIN, MX) in queries


@pytest.mark.parametrize(
    "record",
    [
        "v=spf1 include:relay.example.test -all",
        "v=spf1 redirect=relay.example.test",
    ],
)
def test_delegated_policy(environment, record):

    evaluator, records, queries = environment

    records[(DOMAIN, TXT)] = [txt(record)]

    records[
        ("relay.example.test.", TXT)
    ] = [
        txt("v=spf1 ip4:192.0.2.10 -all")
    ]

    assert evaluate(evaluator).status == "pass"

    assert (
        "relay.example.test.", TXT
    ) in queries


def test_exists_macro(environment):

    evaluator, records, queries = environment

    records[(DOMAIN, TXT)] = [
        txt(
            "v=spf1 "
            "exists:%{i}.authorized.example.test "
            "-all"
        )
    ]

    records[
        ("192.0.2.10.authorized.example.test.", A)
    ] = ["192.0.2.1"]

    assert evaluate(evaluator).status == "pass"

    assert (
        "192.0.2.10.authorized.example.test.", A
    ) in queries


def test_confirmed_reverse_dns(environment):

    evaluator, records, _ = environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 ptr -all")
    ]

    records[
        ("10.2.0.192.in-addr.arpa.", PTR)
    ] = [
        "host.sender.example.test."
    ]

    records[
        ("host.sender.example.test.", A)
    ] = [CLIENT]

    assert evaluate(evaluator).status == "pass"


def test_null_reverse_path(environment):

    evaluator, records, queries = environment

    helo = "bounce.example.test"

    records[(helo + ".", TXT)] = [
        txt("v=spf1 ip4:192.0.2.10 -all")
    ]

    result = evaluate(
        evaluator,
        sender="",
        helo=helo,
    )

    assert result.status == "pass"
    assert result.identity == "helo"
    assert result.domain == helo
    assert (helo + ".", TXT) in queries


def test_null_reverse_path_address_literal(environment):

    evaluator, _, queries = environment

    result = evaluate(
        evaluator,
        sender="",
        helo="[192.0.2.10]",
    )

    assert result.status == "none"
    assert result.dns_queries == 0
    assert not queries


def test_lookup_limit(environment):

    evaluator, records, queries = environment

    mechanisms = []

    for index in range(11):

        domain = f"h{index}.example.test"

        mechanisms.append(f"a:{domain}")

        records[(domain + ".", A)] = [
            "198.51.100.20"
        ]

    records[(DOMAIN, TXT)] = [
        txt(
            "v=spf1 "
            + " ".join(mechanisms)
            + " -all"
        )
    ]

    assert evaluate(evaluator).status == "permerror"

    assert len([
        query
        for query in queries
        if query[1] == A
    ]) <= 10


def test_void_lookup_limit(environment):

    evaluator, records, _ = environment

    records[(DOMAIN, TXT)] = [
        txt(
            "v=spf1 "
            "exists:a.example.test "
            "exists:b.example.test "
            "exists:c.example.test "
            "-all"
        )
    ]

    assert evaluate(evaluator).status == "permerror"


def test_invalid_client_address(environment):

    evaluator, _, queries = environment

    with pytest.raises(ValueError):

        evaluate(
            evaluator,
            ip="invalid-address",
        )

    assert not queries


def test_per_evaluation_state(environment):

    evaluator, records, _ = environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 ip4:192.0.2.10 -all")
    ]

    assert evaluate(evaluator).status == "pass"

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 -all")
    ]

    assert evaluate(evaluator).status == "fail"


def test_dns_search_suffix_not_used(environment):

    evaluator, records, queries = environment

    evaluator._resolver.search = [
        dns.name.from_text("internal.example.test.")
    ]

    evaluator._resolver.ndots = 10

    records[
        (
            "sender.example.test.internal.example.test.",
            TXT,
        )
    ] = [
        txt("v=spf1 +all")
    ]

    assert evaluate(evaluator).status == "none"

    assert (DOMAIN, TXT) in queries

    assert not any(
        name.endswith("internal.example.test.")
        for name, _ in queries
    )
