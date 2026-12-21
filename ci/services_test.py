"""Offline checks for contracts spanning the application and network stacks."""
import json
from pathlib import Path
import sys
import unittest

from network_test import resources

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "aws"))
from services import template


class Application(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = template()
        cls.items = cls.doc["Resources"]
        cls.items["ApiTask"] = resources("api")["ApiTask"]

    def test_private_defaults(self):
        names = {"Api", "Web", "Bff", "Auth", "Ai", "Publisher", "Indexer", "Comments", "Vectors"}
        self.assertEqual({n[:-7] for n,r in self.items.items() if r["Type"] == "AWS::ECS::Service"}, names)
        for name in names:
            service = self.items[name+"Service"]["Properties"]
            self.assertEqual(service["LaunchType"], "FARGATE")
            self.assertEqual(self.doc["Parameters"][name+"Count"]["Default"], 0)
            self.assertEqual(service["NetworkConfiguration"]["AwsvpcConfiguration"]["AssignPublicIp"], "DISABLED")
            self.assertTrue(service["DeploymentConfiguration"]["DeploymentCircuitBreaker"]["Rollback"])
            self.assertEqual("LoadBalancers" in service, name in ("Web","Bff"))

    def test_service_discovery(self):
        edge = resources("edge")
        for name, port in dict(Web=8080,Bff=8200,Auth=8201,Api=8000,Ai=8100).items():
            svc = self.items[name+"Service"]["Properties"]
            container, = self.items[name+"Task"]["Properties"]["ContainerDefinitions"]
            mapping, = container["PortMappings"]
            self.assertEqual(mapping["ContainerPort"], port)
            if name in ("Web","Bff"):
                target, = svc["LoadBalancers"]
                self.assertEqual(target["ContainerName"], container["Name"])
                self.assertEqual(target["ContainerPort"], edge[name]["Properties"]["Port"])
            else:
                server, = svc["ServiceConnectConfiguration"]["Services"]
                self.assertEqual(server["PortName"], mapping["Name"])
                self.assertEqual(server["ClientAliases"], [dict(DnsName=name.lower(),Port=port)])
        for client in ("Vectors","Bff"):
            self.assertIn("ApiService", self.items[client+"Service"]["DependsOn"])

    def test_private_data(self):
        data = resources("data")
        for name in ("Identity", "Vector"):
            db = data[name]["Properties"]
            self.assertFalse(db["PubliclyAccessible"])
            self.assertTrue(db["StorageEncrypted"] and db["ManageMasterUserPassword"])
            self.assertEqual(db["VPCSecurityGroups"], [{"Ref":name+"DbGroup"}])
        cache = data["Sessions"]["Properties"]
        self.assertTrue(cache["TransitEncryptionEnabled"] and cache["AtRestEncryptionEnabled"])
        self.assertIn("AuthToken", cache)
        self.assertTrue(data["Events"]["Properties"]["ClientAuthentication"]["Sasl"]["Iam"]["Enabled"])
        for name in ("Api","Auth","Bff","Ai"):
            container, = self.items[name+"Task"]["Properties"]["ContainerDefinitions"]
            self.assertIn("CADENCE_REDIS_TOKEN", {s["Name"] for s in container["Secrets"]})
            self.assertIn("CADENCE_REDIS_HOST", {e["Name"] for e in container["Environment"]})

    def test_broker_permissions(self):
        access = resources("access")
        for sender in ("Documents", "Vectors"):
            for key in (sender+"ToBroker", "BrokerFrom"+sender):
                rule = access[key]["Properties"]
                self.assertEqual((rule["FromPort"], rule["ToPort"]), (9098, 9098))
        for name in ("Publisher","Indexer","Vectors"):
            task = self.items[name+"Task"]["Properties"]
            role = self.items[task["TaskRoleArn"]["Fn::GetAtt"][0]]
            policy, = role["Properties"]["Policies"]
            actions = {a for s in policy["PolicyDocument"]["Statement"] for a in s["Action"]}
            self.assertIn("kafka-cluster:Connect", actions)
            self.assertEqual("kafka-cluster:WriteData" in actions, name == "Publisher")
            self.assertEqual("kafka-cluster:ReadData" in actions, name != "Publisher")
            self.assertNotIn("kafka-cluster:CreateTopic", actions)
            options = {e["Name"]:e["Value"] for e in task["ContainerDefinitions"][0]["Environment"]}
            self.assertEqual(options["CADENCE_KAFKA_AUTH"], "msk-iam")

    def test_credentials(self):
        for name, resource in self.items.items():
            if resource["Type"] != "AWS::ECS::TaskDefinition":
                continue
            container, = resource["Properties"]["ContainerDefinitions"]
            secrets = {s["Name"] for s in container.get("Secrets", [])}
            self.assertEqual("CADENCE_SIGNING_PEM" in secrets, name == "AuthTask")
            if name == "WebTask":
                self.assertFalse(secrets)
            self.assertNotIn("CADENCE_VECTOR_READER_PASSWORD", secrets)
            for value in container.get("Environment", []):
                self.assertNotIn(value["Name"], secrets)
                self.assertNotIn("host.docker.internal", json.dumps(value))
        for role in ("IndexerRead","CommentsRead"):
            policy, = self.items[role]["Properties"]["Policies"]
            statement, = [s for s in policy["PolicyDocument"]["Statement"]
                          if any(a.startswith("s3:") for a in s["Action"])]
            self.assertEqual(statement["Action"], ["s3:GetObject"])


if __name__ == "__main__":
    unittest.main()
