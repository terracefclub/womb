"""Mac witness request/response ledger boundary tests with synthetic encrypted manifests."""

import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rehearsal_pair_witness as witness
import rehearsal_lease as lease
import rehearsal_production_pair as pair


class WitnessTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir="/tmp"); self.root=Path(self.temp.name).resolve(); self.root.chmod(0o700)
        self.run="a"*32; self.storage="b"*32
        now=int(time.time())
        self.plan=pair.Plan(self.run,"c"*64,"d"*64,"e"*64,"f"*64,"1"*64,"2"*64,"3"*64,now+900)
        self.directory=self.root/self.run; self.directory.mkdir(mode=0o700)
        pair.lease.write_private(self.directory/pair.STARTED,{"run":self.run,"approvedSha256":self.plan.approval_sha256()})
        self.snapshots=[]; self.manifests={}
        for i,role in enumerate(lease.ROLES):
            escrow=("encrypted-password-"+role).encode()
            expected={"schema":1,"host":role,"tag":"terrace","snapshotId":str(i+1)*64,
                "configSha256":str(i+3)*64,"escrowSha256":hashlib.sha256(escrow).hexdigest(),
                "files":{"/var/lib/test/file":"a"*64}}
            raw=json.dumps(expected,sort_keys=True,separators=(",", ":")).encode()
            self.manifests[role]=raw
            self.snapshots.append(pair.Snapshot(pair.Host("original",role,i+1,i+10),self.plan.storage_scope,
                expected["snapshotId"],expected["configSha256"],expected["escrowSha256"],"b"*64,now-2,now-1))
        self.snapshots=tuple(self.snapshots)

    def tearDown(self): self.temp.cleanup()

    def call(self, step):
        return pair.Call(self.plan,self.directory,step,120,lambda:False,time.monotonic()+120,time.monotonic)

    def request(self, step):
        return witness.make_request(self.call(step),self.snapshots,self.manifests)

    def response(self, request, offset=0):
        exports=[]
        for i,role in enumerate(lease.ROLES):
            exports.append({"role":role,"exportId":f"{i+5+offset:064x}","observedAt":int(time.time()),
                "artifacts":[{"pathSha256":f"{i*6+j+1+offset:064x}","inodeSha256":f"{i*6+j+10+offset:064x}"}
                             for j in range(3)],
                "manifestSha256":hashlib.sha256(self.manifests[role]).hexdigest(),
                "filesSha256":pair.digest({"/var/lib/test/file":"a"*64})})
        started={"schema":1,"run":self.run,"approvalSha256":self.plan.approval_sha256(),
                 "readerScope":self.plan.reader_scope,"snapshots":[witness.asdict(s) for s in self.snapshots],
                 "step":request["step"],"exports":exports}
        return {"schema":1,"run":self.run,"approvalSha256":self.plan.approval_sha256(),
                "step":request["step"],"readerScope":self.plan.reader_scope,
                "snapshots":[witness.asdict(s) for s in self.snapshots],
                "started":started,"verified":{**started,"verified":True}}

    def test_request_is_json_safe_and_binds_detached_producer_data(self):
        request=self.request(witness.STEPS[0])
        parsed=json.loads(json.dumps(request))
        self.assertEqual(parsed["snapshots"],[witness.asdict(s) for s in self.snapshots])
        self.assertEqual([base64.b64decode(x["manifestB64"]) for x in parsed["producerManifests"]],
                         [self.manifests[r] for r in lease.ROLES])
        bad=dict(self.manifests); bad["app"]=bad["app"].replace(b'"app"',b'"relay"',1)
        with self.assertRaises(pair.Refused): witness.make_request(self.call(witness.STEPS[0]),self.snapshots,bad)

    def test_reader_waits_for_next_tick_before_parsing_either_checkpoint(self):
        for step in witness.STEPS:
            request = self.request(step)
            tick = request["requestedAt"]
            clock = Mock()
            clock.time.return_value = tick - 0.375
            clock.sleep.side_effect = lambda delay: setattr(clock.time, "return_value", tick)
            with self.subTest(step=step), patch.object(witness, "time", clock):
                snapshots, _, _ = witness._parse_request(
                    self.plan, request, deadline=2, monotonic=lambda: 1)
                self.assertEqual(snapshots, self.snapshots)
                clock.sleep.assert_called_once_with(0.375)
                self.assertEqual(request["requestedAt"], tick)

    def test_reader_never_waits_past_lease_expiry(self):
        request = self.request(witness.STEPS[0])
        request["requestedAt"] = self.plan.expires_at
        with patch.object(witness, "time") as clock:
            clock.time.return_value = self.plan.expires_at - 0.25
            with self.assertRaises(pair.Refused):
                witness._parse_request(self.plan, request, deadline=2, monotonic=lambda: 1)
            clock.sleep.assert_not_called()

    def test_future_request_fails_closed(self):
        request = self.request(witness.STEPS[0])
        tick = request["requestedAt"]
        for label, fields, deadline, ticks, sleeps in (
            ("producer", {}, None, [], 0),
            ("wrong scope", {"readerScope": "0"*64}, 2, [], 0),
            ("invalid time", {"requestedAt": True}, 2, [], 0),
            ("large skew", {"requestedAt": tick+1}, 2, [], 0),
            ("insufficient budget", {}, 1.25, [1], 0),
            ("frozen clock", {}, 2, [1, 1.5], 1),
            ("overslept", {}, 2, [1, 2], 1),
        ):
            clock = Mock()
            clock.time.return_value = tick - 0.5
            if label == "overslept":
                clock.sleep.side_effect = lambda delay: setattr(clock.time, "return_value", tick)
            with self.subTest(label=label), patch.object(witness, "time", clock):
                with self.assertRaises(pair.Refused):
                    witness._parse_request(self.plan, {**request, **fields}, deadline=deadline,
                                           monotonic=Mock(side_effect=ticks))
                self.assertEqual(clock.sleep.call_count, sleeps)

    def test_response_verification_writes_both_receipts_for_workflow(self):
        req=self.request(witness.STEPS[0]); response=self.response(req)
        result=witness.verify_response(self.call(witness.STEPS[0]),self.snapshots,req,response)
        self.assertEqual(result,pair.Readback(self.plan.reader_scope,self.snapshots,True))
        start=pair.private_json(self.directory,"production-pair-reader-check-before-retire-started.json")
        verified=pair.private_json(self.directory,"production-pair-reader-check-before-retire-verified.json")
        self.assertEqual(verified,{**start,"verified":True})

    def test_response_replay_and_changed_file_manifest_are_rejected(self):
        req=self.request(witness.STEPS[0]); response=self.response(req)
        witness.verify_response(self.call(witness.STEPS[0]),self.snapshots,req,response)
        with self.assertRaises(pair.Refused): witness.verify_response(self.call(witness.STEPS[0]),self.snapshots,req,response)
        second=self.request(witness.STEPS[1]); next_response=self.response(second,offset=20)
        next_response["started"]["exports"][0]["filesSha256"]="9"*64
        next_response["verified"]={**next_response["started"],"verified":True}
        with self.assertRaises(pair.Refused): witness.verify_response(self.call(witness.STEPS[1]),self.snapshots,second,next_response)


if __name__=="__main__": unittest.main()
