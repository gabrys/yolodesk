import os
import unittest


class QemuOnboardingTests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get("YOLODESK_RUN_QEMU_TESTS") == "1",
        "QEMU-backed tests are opt-in; set YOLODESK_RUN_QEMU_TESTS=1 to run them.",
    )
    def test_first_use_setup_builds_and_starts_vm(self):
        # TODO: Implement an end-to-end test using an isolated Yolodesk instance
        # with /dev/kvm and QEMU available. Start with empty VM state and open
        # the setup page in a mobile-sized browser. Confirm first-use setup is
        # active, change the RAM slider, and wait longer than two VM-status poll
        # intervals; the setup page and selected RAM must remain unchanged.
        # Check that Maple is disabled below 8 GB RAM and available again at or
        # above 8 GB. Build and start the VM, then verify the UI progresses
        # through build/start instead of reverting to "Setup not started", the
        # selected RAM and agents are saved for the VM, and the VM reaches
        # "ready" with onboarding still active at the GitHub-authorization step.
        # Keep GitHub authorization itself outside this test or use a test-only
        # OAuth stub. Preserve logs/screenshots on failure and clean up the VM
        # state and QEMU process after the test.
        self.skipTest("TODO: implement QEMU-backed first-use onboarding test")
