"""Synthetic unit coverage for the bounded Windmill TLS matrix."""
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "platform/windmill-functional/tls_matrix.py"
spec = importlib.util.spec_from_file_location("windmill_tls_matrix", PROGRAM)
matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)


def completed(group="X25519MLKEM768", *, verified=True, protocol=True, status=0):
    lines = []
    if protocol:
        lines.append("Protocol version: TLSv1.3")
    if verified:
        lines.append("Verification: OK")
    lines.append(f"Negotiated TLS1.3 group: {group}")
    return subprocess.CompletedProcess([], status, "\n".join(lines))


class TLSMatrixTests(unittest.TestCase):
    def test_matrix_runs_four_verified_tls13_handshakes_and_reports_groups(self):
        outputs = [completed(), completed("X25519MLKEM768"), completed("X25519"), completed("X25519")]
        with patch.object(matrix.subprocess, "run", side_effect=outputs) as run:
            result = matrix.collect("/synthetic/openssl")
        self.assertEqual(result, {
            "hybrid_only": "X25519MLKEM768", "hybrid_first": "X25519MLKEM768",
            "classical_first": "X25519", "classical_only": "X25519",
        })
        self.assertEqual(run.call_count, 4)
        args = run.call_args_list[0].args[0]
        for expected in ("-connect", "127.0.0.1:443", "-servername", "windmill.terrace.invalid",
                         "-verify_hostname", "windmill.terrace.invalid", "-verify_return_error",
                         "-CAfile", "/etc/ssl/certs/ca-certificates.crt", "-tls1_3"):
            self.assertIn(expected, args)
        self.assertEqual(run.call_args.kwargs["timeout"], 10)
        self.assertIs(run.call_args.kwargs["check"], False)
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], [
            "X25519MLKEM768", "X25519MLKEM768:X25519", "X25519:X25519MLKEM768", "X25519",
        ])

    def test_classical_first_can_improve_but_hybrid_first_cannot_regress(self):
        with patch.object(matrix.subprocess, "run", side_effect=[completed(), completed("X25519")]):
            with self.assertRaisesRegex(matrix.ProbeError, "unexpected group"):
                matrix.collect("/synthetic/openssl")
        outputs = [completed(), completed(), completed("X25519MLKEM768"), completed("X25519")]
        with patch.object(matrix.subprocess, "run", side_effect=outputs):
            result = matrix.collect("/synthetic/openssl")
        self.assertEqual(result["hybrid_first"], "X25519MLKEM768")
        self.assertEqual(result["classical_first"], "X25519MLKEM768")

    def test_rejects_classical_fallback_in_hybrid_only_and_hybrid_in_classical_only(self):
        with patch.object(matrix.subprocess, "run", side_effect=[completed("X25519")]):
            with self.assertRaisesRegex(matrix.ProbeError, "unexpected group"):
                matrix.collect("/synthetic/openssl")
        outputs = [completed(), completed(), completed(), completed("X25519MLKEM768")]
        with patch.object(matrix.subprocess, "run", side_effect=outputs):
            with self.assertRaisesRegex(matrix.ProbeError, "unexpected group"):
                matrix.collect("/synthetic/openssl")

    def test_openssl_classical_peer_key_is_distinct_from_a_named_hybrid_group(self):
        response = completed()
        key = "Peer Temp Key: X25519, 253 bits"
        named = response.stdout
        without_group = named.rsplit("Negotiated", 1)[0]
        response.stdout = without_group + key + "\n"
        with patch.object(matrix.subprocess, "run", return_value=response):
            self.assertEqual(matrix.handshake("/synthetic/openssl", "X25519"), "X25519")
            for content in (named + "\n" + key, without_group + key + "\n" + key,
                            without_group + "Peer Temp Key: X25519, 1 bits",
                            without_group + "Peer Temp Key: X25519MLKEM768, 253 bits"):
                response.stdout = content
                with self.assertRaises(matrix.ProbeError):
                    matrix.handshake("/synthetic/openssl", "X25519")

    def test_rejects_unverified_wrong_protocol_nonzero_and_ambiguous_output(self):
        for response in (completed(verified=False), completed(protocol=False), completed(status=1),
                         subprocess.CompletedProcess([], 0, "Protocol version: TLSv1.3\nVerification: OK\n"),
                         subprocess.CompletedProcess([], 0, "Protocol version: TLSv1.3\nVerification: OK\n"
                                                             "Negotiated TLS1.3 group: X25519\n"
                                                             "Negotiated TLS1.3 group: X25519\n")):
            with self.subTest(response=response), patch.object(matrix.subprocess, "run", return_value=response):
                with self.assertRaises(matrix.ProbeError):
                    matrix.handshake("/synthetic/openssl", "X25519")

    def test_timeout_and_command_errors_are_redacted(self):
        for error in (subprocess.TimeoutExpired(["openssl"], 10, output="private cert material"),
                      OSError("private path detail")):
            with self.subTest(error=type(error).__name__), patch.object(matrix.subprocess, "run", side_effect=error):
                with self.assertRaises(matrix.ProbeError) as caught:
                    matrix.handshake("/synthetic/openssl", "X25519")
                self.assertEqual(str(caught.exception), "TLS handshake command failed")
                self.assertNotIn("private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
