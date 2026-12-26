import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import timelapse_cli as cli


class DeliveryRates(unittest.TestCase):
    def test_defaults(self):
        targets = [cli._parse_spec_target(x,7680,5120,"original")
                   for x in cli.DEFAULT_TARGETS.split(",")]
        self.assertEqual(targets, [(7680,5120,False,"300M"),
                                   (3840,2560,False,"75M"),
                                   (1920,1280,False,"20M")])

    def test_portrait_alias_and_overrides(self):
        self.assertEqual(cli._parse_spec_target("1080p",5120,7680,"original"),(1280,1920,False,"20M"))
        self.assertEqual(cli._parse_spec_target("4k:70M",5120,7680,"original"),(2560,3840,False,"70M"))
        self.assertEqual(cli._parse_spec_target("6k:crf17",7680,5120,"original"),(6000,4000,True,"17"))

    def test_bounds_before_rounding(self):
        for bps,valid in [(64999999,False),(65000000,True),(75000000,True),
                          (80000000,True),(80000001,False),(194896673,False),("N/A",False)]:
            row=cli._video_rate(dict(width=2560,height=3840,bit_rate=str(bps)))
            self.assertIs(row["within_4k_range"],valid)
            self.assertEqual(row["default_target_mbps"],75)
