# Copyright 2026 NuoBiT Solutions SL - Deniz Gallo <dgallo@nuobit.com>
# Copyright 2026 NuoBiT Solutions SL - Eric Antones <eantones@nuobit.com>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import base64
import io
from unittest import mock
from xml.sax.saxutils import escape

import requests
from zeep.transports import Transport

from odoo.addons.component.tests.common import SavepointComponentCase
from odoo.addons.l10n_pt_invoice_spms_verification.models.edi_exchange_record import (
    SpmsVerificationTransport,
)
from odoo.addons.queue_job.job import DEFAULT_PRIORITY, Job
from odoo.addons.queue_job.tests.common import trap_jobs

MODULE = "odoo.addons.l10n_pt_invoice_spms_verification.models.edi_exchange_record"
CLIENT_PATH = MODULE + ".EdiExchangeRecord._l10n_pt_spms_verification_client"
FETCH_PATH = MODULE + ".EdiExchangeRecord._l10n_pt_spms_verification_fetch"
TRANSPORT_PATH = MODULE + ".SpmsVerificationTransport"
SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
WSSE_NS = (
    "http://docs.oasis-open.org/wss/2004/01/"
    "oasis-200401-wss-wssecurity-secext-1.0.xsd"
)
SERVICE_NS = "http://facturaElectronica.service.cc.ccf/"

DOCUMENT_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    "<ApplicationResponse><SyntheticVerificationResult/></ApplicationResponse>"
)
# declared non-UTF-8 encoding: must be stored byte-for-byte
LATIN1_XML = (
    '<?xml version="1.0" encoding="ISO-8859-1"?>'
    "<ApplicationResponse><Mensagem>Prescrição inválida</Mensagem>"
    "</ApplicationResponse>"
).encode("iso-8859-1")
NOT_VERIFIED_YET = "302 - Factura ainda não conferida."


def _result_response(inner):
    """A verification answer as the live service sends it: HTTP 200 with the
    JAX-WS <return> wrapper (probed 2026-08-03)."""
    return (
        200,
        (
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/'
            'soap/envelope/"><soapenv:Body>'
            '<ns2:obterResultadoConferenciaResponse xmlns:ns2="http://'
            'facturaElectronica.service.cc.ccf/"><return>' + inner + "</return>"
            "</ns2:obterResultadoConferenciaResponse>"
            "</soapenv:Body></soapenv:Envelope>"
        ).encode(),
    )


def _document_response(payload):
    """A verification answer carrying the verification document, base64 as the
    service encodes it."""
    return _result_response(
        "<documento>%s</documento>" % base64.b64encode(payload).decode()
    )


def _empty_response():
    """A verification answer without the <return> element, which the WSDL
    allows (minOccurs=0)."""
    return (
        200,
        (
            b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/'
            b'soap/envelope/"><soapenv:Body>'
            b'<ns2:obterResultadoConferenciaResponse xmlns:ns2="http://'
            b'facturaElectronica.service.cc.ccf/"/>'
            b"</soapenv:Body></soapenv:Envelope>"
        ),
    )


def _fault_response(faultstring):
    """A CCF refusal as the live service sends it: HTTP 500 with a SOAP
    fault whose faultstring starts with the code — e.g. the real
    "301 - Factura Inexistente." (probed 2026-08-03)."""
    return (
        500,
        (
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/'
            'soap/envelope/"><soapenv:Body><soapenv:Fault>'
            "<faultcode>soapenv:Server</faultcode>"
            "<faultstring>" + faultstring + "</faultstring>"
            "</soapenv:Fault></soapenv:Body></soapenv:Envelope>"
        ).encode(),
    )


def _empty_body_response():
    """HTTP 500 with a well-formed envelope and an empty Body, as the
    live CCF sends when the broker gets nothing from its backend
    (observed 2026-09-09)."""
    return (
        500,
        (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/'
            b'soap/envelope/"><soapenv:Body/></soapenv:Envelope>'
        ),
    )


class _FakeTransport(SpmsVerificationTransport):
    """The wire, canned. The module builds its real zeep client from
    the shipped WSDL and posts its envelope here; back comes the
    status code and body the live service would send. The WSSE
    header, the request shape, the base64 decoding and the fault
    handling are all zeep's own work, exercised for real."""

    def __init__(self, *answers, side_effect=None):
        super().__init__()
        self.answers = list(answers)
        self.side_effect = side_effect
        self.envelopes = []

    def post_xml(self, address, envelope, headers):
        self.envelopes.append(envelope)
        if self.side_effect is not None:
            raise self.side_effect
        status_code, content = self.answers.pop(0)
        response = requests.Response()
        response.status_code = status_code
        response.reason = "Internal Server Error" if status_code == 500 else "OK"
        response.raw = io.BytesIO(content)
        response.headers["Content-Type"] = "text/xml"
        self.last_status = response.status_code
        return response


class TestSpmsVerificationTransport(SavepointComponentCase):
    """Exercise the polling cron against a mocked CCF web service.

    SavepointComponentCase builds the components registry itself: a
    received document is processed by the parser component right away,
    so the class must not depend on another test class having loaded
    the components before it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.company.country_id = cls.env.ref("base.pt")
        cls.company.vat = "PT999999990"
        cls.company.spms_username = "test-user"
        cls.company.spms_password = "test-secret"
        cls.backend = cls.env.ref("l10n_pt_invoice_spms.spms_backend")
        cls.income_account = cls.env["account.account"].search(
            [
                ("company_id", "=", cls.company.id),
                (
                    "user_type_id",
                    "=",
                    cls.env.ref("account.data_account_type_revenue").id,
                ),
            ],
            limit=1,
        )
        journal_vals = {
            "name": "SPMS Transport Test Sales",
            "code": "TSPT",
            "type": "sale",
            "company_id": cls.company.id,
            "default_account_id": cls.income_account.id,
        }
        if "edi_format_ids" in cls.env["account.journal"]._fields:
            journal_vals["edi_format_ids"] = [(5, 0, 0)]
        cls.journal = cls.env["account.journal"].create(journal_vals)
        cls.partner = cls.env["res.partner"].create(
            {"name": "Transport Partner", "spms_assigned_id": "12345678"}
        )
        cls.invoice = cls.env["account.move"].create(
            {
                "name": "FT TEST/00001",
                "move_type": "out_invoice",
                "partner_id": cls.partner.id,
                "journal_id": cls.journal.id,
                "invoice_date": "2026-05-31",
                "invoice_line_ids": [
                    (
                        0,
                        0,
                        {
                            "name": "Test service",
                            "quantity": 1,
                            "price_unit": 100.0,
                            "account_id": cls.income_account.id,
                            "tax_ids": [(5, 0, 0)],
                        },
                    )
                ],
            }
        )
        cls.invoice.action_post()
        cls.exchange = cls.backend.create_record(
            "l10n_pt_spms",
            {
                "edi_exchange_state": "output_sent_and_processed",
                "model": "account.move",
                "res_id": cls.invoice.id,
            },
        )

    def _run_cron(self, transport):
        """Queue the polls as the scheduled action does, then perform them."""
        with mock.patch(TRANSPORT_PATH, return_value=transport), trap_jobs() as trap:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
            trap.perform_enqueued_jobs()

    def _queued_polls(self):
        """How many polls one run of the scheduled action queues."""
        with trap_jobs() as trap:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
        return trap.jobs_count()

    def _children(self):
        return self.env["edi.exchange.record"].search(
            [
                ("type_id.code", "=", "l10n_pt_spms_verification"),
                ("model", "=", "account.move"),
                ("res_id", "=", self.invoice.id),
            ]
        )

    def _results(self):
        return self.env["spms.invoice.verification"].search(
            [("move_id", "=", self.invoice.id)]
        )

    def _settle(self):
        """A definitive verification result on the invoice, out of band."""
        return self.env["spms.invoice.verification"].create(
            {"move_id": self.invoice.id, "verification_state": "without_errors"}
        )

    def test_request_carries_the_resolution_key(self):
        # the CCF resolves an invoice by (numeroFactura, dataFactura),
        # wrapped in <factura> — the exact shape production submits
        # with, signed with the credentials of the invoice's company
        transport = _FakeTransport(_fault_response(NOT_VERIFIED_YET))
        self._run_cron(transport)
        self.assertEqual(len(transport.envelopes), 1)
        envelope = transport.envelopes[0]
        username = envelope.find(".//{%s}Username" % WSSE_NS)
        self.assertEqual(username.text, "test-user")
        factura = envelope.find(
            "{%s}Body/{%s}obterResultadoConferencia/factura" % (SOAP_NS, SERVICE_NS)
        )
        self.assertIsNotNone(factura)
        self.assertEqual(
            [(child.tag, child.text) for child in factura],
            [
                ("areaConferencia", "3"),
                ("codigoPrestador", "12345678"),
                ("dataFactura", "2026-05-31"),
                ("nif", "999999990"),
                ("numeroFactura", self.invoice._get_spms_invoice_number()),
            ],
        )

    def test_result_record_expected_from_the_first_pass(self):
        # the first run after the sending creates the result record,
        # waiting and empty, as the ACK the sent invoice expects: the
        # sent record knows what it is waiting for from the start
        transport = _FakeTransport(_fault_response(NOT_VERIFIED_YET))
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(len(child), 1)
        self.assertEqual(child.edi_exchange_state, "input_pending")
        self.assertEqual(child.parent_id, self.exchange)
        self.assertFalse(child.exchange_file)
        self.assertFalse(child.exchange_error)
        self.assertEqual(self.exchange.ack_exchange_id, child)
        self.assertTrue(self.exchange.ack_expected)
        self.assertFalse(self._results())
        self.assertEqual(len(transport.envelopes), 1)

    def test_not_verified_yet_keeps_waiting(self):
        # "not verified yet" is the normal answer for weeks: the record
        # keeps waiting, asked again at every run, and every question
        # writes the CCF's words on it (so its last modification is the
        # time of the last question) — nothing else
        transport = _FakeTransport(
            _fault_response(NOT_VERIFIED_YET), _fault_response(NOT_VERIFIED_YET)
        )
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(child.l10n_pt_spms_verification_answer, NOT_VERIFIED_YET)
        child.l10n_pt_spms_verification_answer = False
        self._run_cron(transport)
        self.assertEqual(len(transport.envelopes), 2)
        child = self._children()
        self.assertEqual(len(child), 1)
        self.assertEqual(child.edi_exchange_state, "input_pending")
        self.assertEqual(child.l10n_pt_spms_verification_answer, NOT_VERIFIED_YET)
        self.assertFalse(child.exchange_file)
        self.assertFalse(child.exchange_error)
        self.assertFalse(self._results())

    def test_service_illness_is_an_error_on_reception(self):
        # the real July-2026 outage answered this exact fault for weeks:
        # the record says so, with the reason, and is asked again at the
        # next run — the job itself stays green; the next "not verified
        # yet" clears the error by itself
        transport = _FakeTransport(
            _fault_response("999 - Erro desconhecido."),
            _fault_response(NOT_VERIFIED_YET),
        )
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("999", child.exchange_error)
        self.assertEqual(
            child.l10n_pt_spms_verification_answer, "999 - Erro desconhecido."
        )
        self.assertFalse(child.exchange_error_traceback)
        self.assertFalse(self._results())
        self._run_cron(transport)
        self.assertEqual(len(transport.envelopes), 2)
        self.assertEqual(child.edi_exchange_state, "input_pending")
        self.assertEqual(child.l10n_pt_spms_verification_answer, NOT_VERIFIED_YET)
        self.assertFalse(child.exchange_error)
        self.assertFalse(child.exchange_error_traceback)

    def test_timeout_is_an_error_on_reception(self):
        # transport trouble is written on the record like any other
        # answer, the only one that keeps its traceback; it carries no
        # verdict of the CCF, so the last answer goes blank
        self._run_cron(_FakeTransport(_fault_response(NOT_VERIFIED_YET)))
        child = self._children()
        self.assertEqual(child.l10n_pt_spms_verification_answer, NOT_VERIFIED_YET)
        transport = _FakeTransport(side_effect=requests.Timeout("no answer"))
        self._run_cron(transport)
        self.assertEqual(self._children(), child)
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("did not answer within 60 seconds", child.exchange_error)
        self.assertIn("Timeout", child.exchange_error)
        self.assertNotIn("no answer", child.exchange_error)
        self.assertTrue(child.exchange_error_traceback)
        self.assertFalse(child.l10n_pt_spms_verification_answer)
        self.assertFalse(self._results())

    def test_unreachable_service_is_an_error_on_reception(self):
        # the host itself out of reach: DNS, refused connection, TLS
        transport = _FakeTransport(side_effect=requests.ConnectionError("refused"))
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("could not be reached (connection problem)", child.exchange_error)
        self.assertIn("ConnectionError", child.exchange_error)
        self.assertNotIn("refused", child.exchange_error)
        self.assertTrue(child.exchange_error_traceback)
        self.assertFalse(self._results())

    def test_empty_body_server_error_is_an_error_on_reception(self):
        # the live shape of September 2026: the message names the server
        # error and exception class without copying the service's answer
        transport = _FakeTransport(_empty_body_response())
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("HTTP 500 Internal Server Error", child.exchange_error)
        self.assertIn("Fault", child.exchange_error)
        self.assertNotIn("Unknown fault occured", child.exchange_error)
        self.assertNotIn(_empty_body_response()[1].decode(), child.exchange_error)
        self.assertTrue(child.exchange_error_traceback)
        self.assertFalse(self._results())

    def test_malformed_answer_is_an_error_on_reception(self):
        # an outage page instead of SOAP is transport trouble too,
        # whether it is not XML at all or an error page without any
        # CCF verdict in it: a server error is named as such, anything
        # else is only reported as not interpretable
        for answer, wording in (
            ((200, b"this is not xml"), "could not be interpreted (HTTP 200 OK)"),
            (
                (503, b"<html><body>Service Unavailable</body></html>"),
                "server error (HTTP 503",
            ),
            ((500, b""), "server error (HTTP 500 Internal Server Error)"),
        ):
            with self.subTest(answer=answer):
                transport = _FakeTransport(answer)
                self._run_cron(transport)
                child = self._children()
                self.assertEqual(child.edi_exchange_state, "input_receive_error")
                self.assertIn(wording, child.exchange_error)
                self.assertFalse(self._results())

    def test_answer_off_the_contract_is_an_error_on_reception(self):
        # an answer zeep cannot map on the WSDL is a change of contract,
        # not a quiet "no result yet" — and it came over HTTP 200, so
        # it is not laid on SPMS
        transport = _FakeTransport(_result_response("<somethingElse>x</somethingElse>"))
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("could not be interpreted (HTTP 200 OK)", child.exchange_error)
        self.assertNotIn("SPMS", child.exchange_error)
        self.assertTrue(child.exchange_error_traceback)
        self.assertFalse(self._results())

    def test_long_unusable_answer_is_not_in_the_message(self):
        # No excerpt of an arbitrary answer belongs in the error fields.
        status_code, content = _result_response(
            "<somethingElse>%s</somethingElse>" % ("x" * 3000)
        )
        transport = _FakeTransport((status_code, content))
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertNotIn("somethingElse", child.exchange_error)
        self.assertNotIn("x" * 10, child.exchange_error)
        self.assertNotIn("x" * 10, child.exchange_error_traceback)
        self.assertFalse(self._results())

    def test_transport_records_the_http_status(self):
        # The real transport, which the fake bypasses, returns the response
        # unchanged and retains only its numeric status for diagnostics.
        transport = SpmsVerificationTransport()
        response = requests.Response()
        response.status_code = 500
        response.reason = "Internal Server Error"
        response._content = b"<soapenv:Envelope/>"
        with mock.patch.object(Transport, "post", return_value=response):
            returned = transport.post("http://example.invalid", "<x/>", {})
        self.assertIs(returned, response)
        self.assertEqual(transport.last_status, 500)
        self.assertFalse(hasattr(transport, "last_reason"))
        self.assertFalse(hasattr(transport, "last_body"))

    def test_echoed_request_is_not_persisted(self):
        # A broker can echo our request instead of returning a SOAP fault.
        # Exercise the real WSSE client and transport with a fake HTTP reply.
        transport = SpmsVerificationTransport()

        def echo_request(address, message, headers):
            response = requests.Response()
            response.status_code = 500
            response.reason = "Internal Server Error"
            response.encoding = "utf-8"
            response._content = message
            return response

        with mock.patch.object(Transport, "post", side_effect=echo_request) as post:
            self._run_cron(transport)
        post.assert_called_once()
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("HTTP 500 Internal Server Error", child.exchange_error)
        self.assertIn("Fault", child.exchange_error)
        child.invalidate_cache(["exchange_error", "exchange_error_traceback"])
        sent = post.call_args[0][1].decode()
        for value in (self.company.spms_username, self.company.spms_password):
            self.assertIn(value, sent)
            self.assertNotIn(value, child.exchange_error)
            self.assertNotIn(value, child.exchange_error_traceback)
        self.assertNotIn("Envelope", child.exchange_error)
        self.assertNotIn("Envelope", child.exchange_error_traceback)
        self.assertIn(
            "_l10n_pt_spms_verification_fetch", child.exchange_error_traceback
        )
        self.assertFalse(self._results())

    def test_malformed_answer_is_not_in_exception_diagnostics(self):
        # zeep includes invalid XML in its exception as a bytes repr. The
        # rule must also cover JSON and plain text, with no field-name filter.
        for payload in (
            b"<broken>synthetic-confidential-value",
            b'{"arbitrary": "synthetic-confidential-value"}',
            b"synthetic-confidential-value",
        ):
            with self.subTest(payload=payload):
                self._run_cron(_FakeTransport((500, payload)))
                child = self._children()
                self.assertEqual(child.edi_exchange_state, "input_receive_error")
                self.assertIn("HTTP 500 Internal Server Error", child.exchange_error)
                self.assertIn("TransportError", child.exchange_error_traceback)
                for text in (child.exchange_error, child.exchange_error_traceback):
                    self.assertNotIn("synthetic-confidential-value", text)
                self.assertFalse(self._results())

    def test_coded_fault_does_not_persist_remote_text(self):
        for code in ("301", "999", "777"):
            with self.subTest(code=code):
                transport = _FakeTransport(
                    _fault_response(escape(code + " - synthetic-confidential-value"))
                )
                self._run_cron(transport)
                child = self._children()
                self.assertEqual(child.edi_exchange_state, "input_receive_error")
                self.assertIn(code, child.exchange_error)
                self.assertNotIn("synthetic-confidential-value", child.exchange_error)
                self.assertFalse(child.exchange_error_traceback)

    def test_connection_error_does_not_persist_exception_values(self):
        for error_class in (requests.Timeout, requests.ConnectionError):
            with self.subTest(error_class=error_class):
                error = error_class("synthetic-confidential-value")
                error.__cause__ = ValueError("synthetic-confidential-cause")
                transport = _FakeTransport(side_effect=error)
                self._run_cron(transport)
                child = self._children()
                self.assertEqual(child.edi_exchange_state, "input_receive_error")
                for text in (child.exchange_error, child.exchange_error_traceback):
                    self.assertIn(error_class.__name__, text)
                    self.assertNotIn("synthetic-confidential", text)

    def test_untrusted_http_reason_is_not_persisted(self):
        transport = SpmsVerificationTransport()
        response = requests.Response()
        response.status_code = 500
        response.reason = "synthetic-confidential-reason"
        response._content = _empty_body_response()[1]
        with mock.patch.object(Transport, "post", return_value=response):
            self._run_cron(transport)
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("HTTP 500 Internal Server Error", child.exchange_error)
        self.assertNotIn("synthetic-confidential-reason", child.exchange_error)
        self.assertNotIn(
            "synthetic-confidential-reason", child.exchange_error_traceback
        )

    def test_answer_without_document_is_an_error_on_reception(self):
        # an answer the WSDL allows but that carries neither a document
        # nor a fault code must never pass for a quiet "no result yet"
        for answer in (
            _result_response("<numeroFactura>FT TEST/00001</numeroFactura>"),
            _empty_response(),
        ):
            with self.subTest(answer=answer):
                transport = _FakeTransport(answer)
                self._run_cron(transport)
                child = self._children()
                self.assertEqual(child.edi_exchange_state, "input_receive_error")
                self.assertIn("without a verification document", child.exchange_error)
                self.assertFalse(child.exchange_error_traceback)
                self.assertFalse(self._results())

    def test_unknown_invoice_is_an_error_on_reception(self):
        # "factura inexistente" on an invoice sent successfully is a
        # condition of the CCF written where the user looks, and the
        # invoice keeps being asked for until the CCF answers
        transport = _FakeTransport(
            _fault_response("301 - Factura Inexistente."),
            _document_response(DOCUMENT_XML.encode()),
        )
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(len(child), 1)
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("301", child.exchange_error)
        self.assertIn(self.invoice.name, child.exchange_error)
        self.assertEqual(
            child.l10n_pt_spms_verification_answer, "301 - Factura Inexistente."
        )
        self.assertFalse(child.exchange_error_traceback)
        self.assertFalse(self._results())
        self._run_cron(transport)
        self.assertEqual(len(transport.envelopes), 2)
        self.assertEqual(self._children(), child)
        self.assertEqual(child._get_file_content(), DOCUMENT_XML)
        # the document is the answer: the CCF's last words go blank
        self.assertFalse(child.l10n_pt_spms_verification_answer)
        self.assertIn(
            child.edi_exchange_state, ["input_processed", "input_processed_error"]
        )

    def test_unexpected_return_code_is_an_error_on_reception(self):
        # a return code outside the known ones is not silently ignored
        transport = _FakeTransport(_fault_response("303 - Sem resultado."))
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_receive_error")
        self.assertIn("303", child.exchange_error)
        self.assertFalse(child.exchange_error_traceback)
        self.assertFalse(self._results())

    def test_document_received_and_processed(self):
        transport = _FakeTransport(_document_response(DOCUMENT_XML.encode()))
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(len(child), 1)
        self.assertEqual(child.parent_id, self.exchange)
        self.assertEqual(child._get_file_content(), DOCUMENT_XML)
        # whatever the processing outcome, the payload must stay stored
        self.assertIn(
            child.edi_exchange_state,
            ["input_received", "input_processed", "input_processed_error"],
        )
        # the reception is the arrival of the ACK the sent invoice expects
        self.assertTrue(child.exchanged_on)
        self.assertEqual(self.exchange.ack_received_on, child.exchanged_on)
        # one message on the invoice for the reception itself
        received = self.invoice.message_ids.filtered(
            lambda message: child.identifier in (message.body or "")
            and "received successfully" in (message.body or "")
        )
        self.assertEqual(len(received), 1)
        # while the fetched document waits for processing, no re-poll
        transport = _FakeTransport()
        self._run_cron(transport)
        self.assertFalse(transport.envelopes)
        self.assertEqual(self._children(), child)

    def test_wrapped_base64_document_is_decoded(self):
        # the live service line-wraps the base64 payload (XSD
        # base64Binary allows whitespace): a real answer probed on
        # 2026-08-06 carries 3016 newlines inside <documento>
        encoded = base64.b64encode(DOCUMENT_XML.encode()).decode()
        wrapped = "\n".join(encoded[i : i + 76] for i in range(0, len(encoded), 76))
        transport = _FakeTransport(
            _result_response("<documento>%s</documento>" % wrapped)
        )
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(len(child), 1)
        self.assertEqual(child._get_file_content(), DOCUMENT_XML)

    def test_latin1_document_stored_verbatim(self):
        transport = _FakeTransport(_document_response(LATIN1_XML))
        self._run_cron(transport)
        child = self._children()
        self.assertEqual(len(child), 1)
        self.assertEqual(base64.b64decode(child.exchange_file), LATIN1_XML)

    def test_definitive_result_not_polled(self):
        self._settle()
        self.assertEqual(self._queued_polls(), 0)
        self.assertFalse(self._children())

    def test_cancelled_invoice_not_polled(self):
        # the sender refuses cancelling an invoice SPMS has accepted, so the
        # case is an invoice cancelled while its sending was still pending
        self.exchange.edi_exchange_state = "output_pending"
        self.invoice.button_cancel()
        self.exchange.edi_exchange_state = "output_sent_and_processed"
        self.assertEqual(self._queued_polls(), 0)
        self.assertFalse(self._children())

    def test_cron_queues_one_poll_per_invoice(self):
        # the scheduled action never calls the CCF itself: one job per
        # waiting result, not repeated while the previous one is pending
        with mock.patch(CLIENT_PATH) as factory:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
        factory.assert_not_called()
        child = self._children()
        self.assertEqual(len(child), 1)
        jobs = self.env["queue.job"].search(
            [("method_name", "=", "action_l10n_pt_spms_verification_poll")]
        )
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs.record_ids, [child.id])
        self.assertTrue(jobs.identity_key)

    def _fail_queued_poll(self):
        """Queue one real poll job and fail it the way queue_job does
        when its retries run out."""
        with mock.patch(CLIENT_PATH) as factory:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
        factory.assert_not_called()
        record = self.env["queue.job"].search(
            [("method_name", "=", "action_l10n_pt_spms_verification_poll")]
        )
        self.assertEqual(len(record), 1)
        job = Job.load(self.env, record.uuid)
        job.retry = 5
        job.set_failed(exc_info="Max. retries (5) reached")
        job.store()
        self.assertEqual(record.state, "failed")
        return record

    def test_failed_poll_is_requeued_not_duplicated(self):
        # a poll that failed is final for queue_job: the next run
        # re-activates that job instead of queueing a second
        record = self._fail_queued_poll()
        with mock.patch(CLIENT_PATH) as factory:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
        factory.assert_not_called()
        jobs = self.env["queue.job"].search(
            [("method_name", "=", "action_l10n_pt_spms_verification_poll")]
        )
        self.assertEqual(jobs, record)
        self.assertEqual(record.state, "pending")
        self.assertEqual(record.retry, 0)

    def test_polls_go_behind_other_jobs(self):
        # a CCF that does not answer makes every poll wait: behind each job
        # of the default priority, the polls hold up other work for one poll
        # at most
        with mock.patch(CLIENT_PATH) as factory:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
        factory.assert_not_called()
        jobs = self.env["queue.job"].search(
            [("method_name", "=", "action_l10n_pt_spms_verification_poll")]
        )
        self.assertEqual(len(jobs), 1)
        self.assertGreater(jobs.priority, DEFAULT_PRIORITY)

    def test_requeued_poll_goes_behind_other_jobs(self):
        # a failed poll queued with the default priority goes behind the
        # other jobs too once the next run re-activates it
        record = self._fail_queued_poll()
        record.priority = DEFAULT_PRIORITY
        with mock.patch(CLIENT_PATH) as factory:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
        factory.assert_not_called()
        self.assertEqual(record.state, "pending")
        self.assertGreater(record.priority, DEFAULT_PRIORITY)

    def test_polls_run_on_their_own_channel(self):
        # the job runner caps the polls only through this name in the
        # channels line of the Odoo configuration
        with mock.patch(CLIENT_PATH) as factory:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
        factory.assert_not_called()
        jobs = self.env["queue.job"].search(
            [("method_name", "=", "action_l10n_pt_spms_verification_poll")]
        )
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs.channel, "root.spms_verification")

    def test_requeued_poll_moves_to_its_own_channel(self):
        # a failed poll queued on the root channel, before the module had a
        # channel of its own, moves to it once the next run re-activates it
        record = self._fail_queued_poll()
        record.channel = "root"
        with mock.patch(CLIENT_PATH) as factory:
            self.env["edi.exchange.record"]._cron_l10n_pt_spms_verification_update()
        factory.assert_not_called()
        self.assertEqual(record.state, "pending")
        self.assertEqual(record.channel, "root.spms_verification")

    def test_failed_poll_of_settled_invoice_left_alone(self):
        # the failed job of an invoice verified meanwhile is not revived
        record = self._fail_queued_poll()
        self._settle()
        self.assertEqual(self._queued_polls(), 0)
        self.assertEqual(record.state, "failed")

    def test_job_skips_invoice_settled_meanwhile(self):
        # a result may land between queueing and running: the job must
        # not ask the CCF again
        child = self.exchange.exchange_create_ack_record(
            edi_exchange_state="input_pending"
        )
        self._settle()
        with mock.patch(CLIENT_PATH) as factory:
            child.action_l10n_pt_spms_verification_poll()
        factory.assert_not_called()

    def test_verification_result_is_the_ack_of_the_sent_invoice(self):
        # edi_oca models an expected answer document as the ACK of the
        # exchange: the sending type of l10n_pt_invoice_spms names our
        # verification result type as its ACK type, so a sent invoice knows it
        # is waiting for its result and shows when it arrived
        send_type = self.env.ref("l10n_pt_invoice_spms.spms_exchange_type")
        verification_type = self.env.ref(
            "l10n_pt_invoice_spms_verification.spms_verification_exchange_type"
        )
        self.assertEqual(send_type.ack_type_id, verification_type)
        self.assertTrue(self.exchange.ack_expected)
        self.assertTrue(self.exchange.needs_ack())
        self.assertFalse(self.exchange.ack_exchange_id)
        self.assertFalse(self.exchange.ack_received_on)
        child = self.backend.create_record(
            "l10n_pt_spms_verification",
            {
                "edi_exchange_state": "input_received",
                "model": "account.move",
                "res_id": self.invoice.id,
                "parent_id": self.exchange.id,
            },
        )
        self.assertEqual(self.exchange.ack_exchange_id, child)
        self.assertFalse(self.exchange.needs_ack())
        self.assertTrue(child.exchanged_on)
        self.assertEqual(self.exchange.ack_received_on, child.exchanged_on)
        # the result itself answers nothing: no ACK expected on it, even
        # when computed in one batch with the sent invoice
        self.env["edi.exchange.record"].invalidate_cache(["ack_expected"])
        records = self.exchange | child
        self.assertEqual(records.mapped("ack_expected"), [True, False])

    def test_credit_note_not_polled(self):
        """A sent credit note travels through the same exchange type, but
        the CCF verifies invoices only: a nota is never polled, its sent
        record expects no verification result and gets no result record."""
        self._settle()
        credit_note = self.env["account.move"].create(
            {
                "name": "NC TEST/00001",
                "move_type": "out_refund",
                "partner_id": self.partner.id,
                "journal_id": self.journal.id,
                "invoice_date": "2026-06-30",
                "invoice_line_ids": [
                    (
                        0,
                        0,
                        {
                            "name": "Test service",
                            "quantity": 1,
                            "price_unit": 10.0,
                            "account_id": self.income_account.id,
                            "tax_ids": [(5, 0, 0)],
                        },
                    )
                ],
            }
        )
        credit_note.action_post()
        sent_note = self.backend.create_record(
            "l10n_pt_spms",
            {
                "edi_exchange_state": "output_sent_and_processed",
                "model": "account.move",
                "res_id": credit_note.id,
            },
        )
        self.assertFalse(sent_note.ack_expected)
        self.assertEqual(self._queued_polls(), 0)
        self.assertFalse(sent_note.related_exchange_ids)

    def test_debit_note_not_polled(self):
        """A debit note is an out_invoice hanging from its origin: sent
        through the same exchange type, it expects no verification result
        either, and a waiting result record of it — whatever created it —
        is never asked for."""
        self._settle()
        wizard = (
            self.env["account.debit.note"]
            .with_context(active_model="account.move", active_ids=self.invoice.ids)
            .create({"date": "2026-06-30", "copy_lines": True})
        )
        wizard.create_debit()
        debit_note = self.invoice.debit_note_ids
        self.assertEqual(len(debit_note), 1)
        debit_note.action_post()
        sent_note = self.backend.create_record(
            "l10n_pt_spms",
            {
                "edi_exchange_state": "output_sent_and_processed",
                "model": "account.move",
                "res_id": debit_note.id,
            },
        )
        self.assertFalse(sent_note.ack_expected)
        self.assertEqual(self._queued_polls(), 0)
        self.assertFalse(sent_note.related_exchange_ids)
        child = sent_note.exchange_create_ack_record(edi_exchange_state="input_pending")
        self.assertEqual(self._queued_polls(), 0)
        self.assertEqual(child.edi_exchange_state, "input_pending")

    def test_output_sent_also_polled(self):
        self.exchange.edi_exchange_state = "output_sent"
        transport = _FakeTransport(_fault_response(NOT_VERIFIED_YET))
        self._run_cron(transport)
        self.assertEqual(len(transport.envelopes), 1)

    def test_generic_input_sync_leaves_the_result_records_alone(self):
        # a waiting result has no receive component: the input sync
        # of edi_oca must not pick it up, the module's own
        # scheduled action asks the CCF instead
        self._run_cron(_FakeTransport(_fault_response(NOT_VERIFIED_YET)))
        child = self._children()
        self.assertEqual(child.edi_exchange_state, "input_pending")
        self.assertFalse(child.exchange_file)
        pending = self.env["edi.exchange.record"].search(
            self.backend._input_pending_records_domain()
        )
        self.assertNotIn(child, pending)

    def test_unexpected_failure_fails_the_job(self):
        # a software failure is the only thing that turns a job red,
        # and it leaves the record exactly as it was
        with mock.patch(FETCH_PATH, side_effect=RuntimeError("a bug")):
            with self.assertRaises(RuntimeError):
                self._run_cron(_FakeTransport())
        child = self._children()
        self.assertEqual(len(child), 1)
        self.assertEqual(child.edi_exchange_state, "input_pending")
        self.assertFalse(child.exchange_error)
        self.assertFalse(child.exchange_error_traceback)

    def test_cron_ships_active(self):
        # standard polling pattern: always on, the empty work queue is the gate
        cron = self.env.ref(
            "l10n_pt_invoice_spms_verification.cron_spms_verification_update"
        )
        self.assertTrue(cron.active)
        self.assertIn("_cron_l10n_pt_spms_verification_update", cron.code)
