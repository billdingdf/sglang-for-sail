"""Gate regression for the DSA dual-graph variant factory on PPU/Sail.

Commit 403e22f8a56 extended the factory gate from is_hip() to
(is_hip() or is_sail()), which made DecodeCudaGraphRunner call
DsaGraphVariants.select() on every decode graph replay. Under the overlap
scheduler + EAGLE speculative decode there is no seq_lens_cpu host mirror, so
the selector fell back to a device scalar readback (.item()) that forces an
implicit blocking device->host synchronize per step and regressed decode
throughput. The gate was reverted to is_hip() only, restoring the v0.5.23
behavior: no graph variants are created on Sail.

This is a CPU-only logic regression: no device, model weights, or server.
Run directly:
    python3 test/ppu/unit/layers/attention/test_dsa_graph_variants_gate.py -v
Or with pytest (no special env vars):
    python3 -m pytest test/ppu/unit/layers/attention/ -q
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

# Import the patched modules before any patch is active: model_config binds
# sglang.srt.utils helpers at import time, and importing it inside a patch
# window would permanently capture the mocks for the whole pytest process.
import sglang.srt.configs.model_config  # noqa: F401
import sglang.srt.utils  # noqa: F401
from sglang.srt.layers.attention.graph_variants import (
    DsaGraphVariants,
    create_attention_graph_variants,
)
from sglang.test.test_utils import CustomTestCase

_HF_CONFIG = SimpleNamespace()


class TestDsaGraphVariantsGate(CustomTestCase):
    def _create(self, *, is_hip, is_sail, is_dsa=True, kpool=1, topk=64):
        # create_attention_graph_variants imports these helpers at call time,
        # so patching the source modules controls every branch of the gate.
        with (
            patch("sglang.srt.utils.is_hip", return_value=is_hip),
            patch("sglang.srt.utils.is_sail", return_value=is_sail),
            patch(
                "sglang.srt.configs.model_config.is_deepseek_dsa",
                return_value=is_dsa,
            ),
            patch(
                "sglang.srt.configs.model_config.get_dsa_index_kpool",
                return_value=kpool,
            ),
            patch(
                "sglang.srt.configs.model_config.get_dsa_index_topk",
                return_value=topk,
            ),
        ):
            return create_attention_graph_variants(_HF_CONFIG)

    def test_sail_factory_stays_disabled(self):
        # PPU/Sail with a DSA config: no dual-graph variants, so select() is
        # never called and the per-step device readback sync cannot appear.
        self.assertIsNone(self._create(is_hip=False, is_sail=True))

    def test_hip_path_behavior_unchanged(self):
        # ROCm keeps creating the variants exactly as before the revert.
        variants = self._create(is_hip=True, is_sail=False)
        self.assertIsInstance(variants, DsaGraphVariants)
        self.assertEqual(variants.index_topk, 64)

    def test_hip_kpool_above_one_stays_disabled(self):
        self.assertIsNone(self._create(is_hip=True, is_sail=False, kpool=2))

    def test_non_dsa_config_disabled_on_both_platforms(self):
        self.assertIsNone(self._create(is_hip=True, is_sail=False, is_dsa=False))
        self.assertIsNone(self._create(is_hip=False, is_sail=True, is_dsa=False))


if __name__ == "__main__":
    unittest.main()
