"""Run with the same Python environment as cfn-lint."""
from ipaddress import ip_network
from pathlib import Path
import unittest
from cfnlint.decode import decode


def resources(name):
    template, errors = decode(str(Path(__file__).resolve().parents[1] / "deploy" / "aws" / (name + ".yaml")))
    if errors:
        raise ValueError(errors)
    return template["Resources"]


class NetworkTests(unittest.TestCase):
    def test_routing(self):
        net = resources("network")
        routes = [r["Properties"] for r in net.values() if r["Type"] == "AWS::EC2::Route"]
        self.assertEqual({p["RouteTableId"]["Ref"] for p in routes},
                         {"EdgeRoutes", "AppRoutesA", "AppRoutesB"})
        self.assertEqual(len(routes), 3)
        self.assertEqual(net["AppInternetB"]["Properties"]["NatGatewayId"]["Fn::If"],
                         ["MultiNat", {"Ref":"NatB"}, {"Ref":"NatA"}])
        self.assertEqual(net["NatB"]["Condition"], "MultiNat")
        ranges = []
        for zone in "AB":
            for tier in ("Edge", "App", "Data"):
                name = tier + zone
                props = net[name]["Properties"]
                self.assertFalse(props["MapPublicIpOnLaunch"])
                binding = net["Bind"+name]["Properties"]
                self.assertEqual(binding["SubnetId"]["Ref"], name)
                self.assertEqual(binding["RouteTableId"]["Ref"], tier+"Routes"+(zone if tier=="App" else ""))
                subnet = ip_network(props["CidrBlock"]["Fn::Sub"].replace("${NetworkPrefix}", "10.42"))
                self.assertFalse(any(subnet.overlaps(previous) for previous in ranges))
                ranges.append(subnet)
        self.assertEqual({a["Ref"] for a in net["ObjectRoute"]["Properties"]["RouteTableIds"]},
                         {"AppRoutesA", "AppRoutesB"})

    def test_private_paths(self):
        access = resources("access")
        incoming, outgoing = set(), set()
        for resource in access.values():
            p = resource["Properties"]
            if resource["Type"] == "AWS::EC2::SecurityGroup":
                self.assertNotIn("SecurityGroupIngress", p)
                self.assertTrue(p["SecurityGroupEgress"])
                continue
            self.assertEqual(p["IpProtocol"], "tcp")
            self.assertEqual(p["FromPort"], p["ToPort"])
            if "SourceSecurityGroupId" in p:
                incoming.add((p["SourceSecurityGroupId"]["Ref"], p["GroupId"]["Ref"], p["ToPort"]))
            else:
                outgoing.add((p["GroupId"]["Ref"], p["DestinationSecurityGroupId"]["Ref"], p["ToPort"]))
        foundation = resources("foundation")
        rule, = foundation["DatabaseGroup"]["Properties"]["SecurityGroupIngress"]
        self.assertEqual(rule["SourceSecurityGroupId"]["Fn::GetAtt"], ["ApiGroup","GroupId"])
        incoming.add(("ApiGroup", "CoreGroup", rule["ToPort"]))
        self.assertEqual(incoming, outgoing)
        expected = {
            "EdgeGroup": {("WebGroup",8080), ("BffGroup",8200)},
            "WebGroup": set(),
            "BffGroup": {("ApiGroup",8000), ("AuthGroup",8201), ("RedisGroup",6379)},
        }
        for group, targets in expected.items():
            self.assertEqual({(b,p) for a,b,p in incoming if a == group}, targets)
        self.assertEqual({a for a,b,p in incoming if b == "CoreGroup"}, {"ApiGroup","DocumentsGroup"})
        self.assertIn(("VectorsGroup","ApiGroup",8000), incoming)

    def test_browser_routes(self):
        edge = resources("edge")
        self.assertEqual(edge["HttpsIngress"]["Properties"]["CidrIp"], {"Ref":"ClientCidr"})
        self.assertEqual(edge["Https"]["Properties"]["Protocol"], "HTTPS")
        for name in ("Bff", "Web"):
            self.assertEqual(edge[name]["Properties"]["TargetType"], "ip")
        self.assertEqual(edge["Bff"]["Properties"]["HealthCheckPath"], "/health/live")
        for name in ("BrowserApi", "GithubCallback"):
            p = edge[name]["Properties"]
            self.assertEqual(p["Actions"][0]["TargetGroupArn"], {"Ref":"Bff"})
        self.assertIn("/api/*", edge["BrowserApi"]["Properties"]["Conditions"][0]["PathPatternConfig"]["Values"])


if __name__ == "__main__":
    unittest.main()
