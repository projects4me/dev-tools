"""AresTestImage and AresSuite: the image and throwaway container `p4m test pytest` runs an Ares checkout's
suite in."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import testenv  # noqa: E402

SHARED = {"Image": "sha256:started-from",
          "Config": {"Image": "p4m/ares:dev", "Env": ["ANTHROPIC_API_KEY=secret", "GAIA_CLIENT_SECRET=s"]},
          "State": {"Running": True}, "NetworkSettings": {"Networks": {"backend": {}}}}
BASE_ID = "sha256:current"


class Docker:
    """Records docker calls in place of testenv._docker. `images` are the tags `image inspect` finds, `labelled` the
    (tag, built-from id) Ares test images `image ls` lists and `used` the tags a container runs on."""

    def __init__(self, images=(), labelled=(), used=()):
        self.calls, self.images, self.labelled, self.used = [], set(images), list(labelled), set(used)

    def __call__(self, *args, check=True, input=None, text=True):
        self.calls.append(args)
        out, rc = "", 0
        if args[:2] == ("image", "inspect"):
            if args[2] == "--format":
                out = BASE_ID if args[-1] == "p4m/ares:dev" else ""
                rc = 0 if out else 1
            else:
                rc = 0 if args[2] in self.images else 1
        elif args[:2] == ("image", "ls"):
            out = "\n".join(f"{tag}\t{base}" for tag, base in self.labelled)
        elif args[0] == "ps":
            out = "abc" if args[-1].split("=", 1)[1] in self.used else ""
        return subprocess.CompletedProcess(args, rc, out, "")


class AresTestImageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.checkout = Path(self.tmp.name).resolve() / "ares"
        self.checkout.mkdir()
        (self.checkout / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
        (self.checkout / "requirements-dev.txt").write_text("-r requirements.txt\npytest\n", encoding="utf-8")
        self.image = testenv.AresTestImage(self.checkout)
        self.tag = self.image.tag(BASE_ID, self.image.requirements())

    def tearDown(self):
        self.tmp.cleanup()

    def _ensure(self, docker, shared=SHARED):
        with mock.patch.object(testenv, "inspect", side_effect={"ares-dev": shared}.get), \
                mock.patch.object(testenv, "_docker", docker), \
                mock.patch.object(testenv, "preparing", mock.MagicMock()):
            return testenv.AresSuite(self.checkout).prepare()

    def test_existing_image_is_used_without_building_or_pruning(self):
        docker = Docker(images=[self.tag])
        self.assertEqual(self._ensure(docker), (self.tag, []))
        self.assertFalse({"build", "rm"} & {a for c in docker.calls for a in c[:2]})

    def test_image_is_keyed_by_the_current_id_of_ares_devs_image_name(self):
        tag, _ = self._ensure(Docker(images=[self.tag]))
        self.assertEqual(tag, self.tag)
        self.assertNotEqual(self.image.tag(SHARED["Image"], self.image.requirements()), tag)

    def test_build_prunes_only_unused_images_of_an_older_ares_dev_image(self):
        docker = Docker(labelled=[(self.tag, BASE_ID), ("p4m-test-ares:sibling", BASE_ID),
                                  ("p4m-test-ares:old", "sha256:older"), ("p4m-test-ares:busy", "sha256:older")],
                        used=["p4m-test-ares:busy"])
        with mock.patch.object(testenv.AresTestImage, "build", return_value=True) as build:
            tag, notes = self._ensure(docker)
        build.assert_called_once_with("p4m/ares:dev", BASE_ID, self.tag, self.image.requirements())
        removed = [c[2] for c in docker.calls if c[:2] == ("image", "rm")]
        self.assertEqual(removed, ["p4m-test-ares:old"])     # a sibling may be another run's, about to start
        self.assertIn("built", notes[0])
        self.assertIn("p4m-test-ares:old", notes[1])

    def test_build_context_holds_the_requirements_and_a_dockerfile_from_the_base(self):
        seen, calls = {}, []

        def docker(*args, **kw):
            calls.append(args)
            if args[0] == "build":
                seen.update({p.name: p.read_text(encoding="utf-8") for p in Path(args[-1]).iterdir()})
            return subprocess.CompletedProcess(args, 1 if args[0] == "image" else 0, "", "")
        with mock.patch.object(testenv, "_docker", docker):
            self.assertTrue(testenv.AresTestImage.build("p4m/ares:dev", BASE_ID, self.tag, self.image.requirements()))
        self.assertEqual(sorted(seen), ["Dockerfile", "requirements-dev.txt", "requirements.txt"])
        self.assertTrue(seen["Dockerfile"].startswith("FROM p4m/ares:dev\n"))
        self.assertIn("-r /tmp/p4m-req/requirements-dev.txt", seen["Dockerfile"])
        self.assertIn(f"{testenv.ARES_BASE_LABEL}={BASE_ID}", calls[-1])

    def test_tag_follows_the_requirements(self):
        self.assertTrue(self.tag.startswith(testenv.ARES_IMAGE + ":"))
        (self.checkout / "requirements-dev.txt").write_text("-r requirements.txt\npytest\nhttpx\n", encoding="utf-8")
        self.assertNotEqual(self.image.tag(BASE_ID, self.image.requirements()), self.tag)

    def test_checkout_without_requirements_txt_still_builds(self):
        (self.checkout / "requirements.txt").unlink()
        self.assertEqual([n for n, _ in self.image.requirements()], ["requirements-dev.txt"])

    def test_missing_ares_dev_is_a_clear_error(self):
        with mock.patch.object(testenv, "inspect", return_value=None), \
                self.assertRaisesRegex(testenv.TestEnvError, "p4m up ares"):
            testenv.AresSuite(self.checkout).prepare()

    def test_missing_base_image_is_a_clear_error(self):
        shared = {**SHARED, "Config": {"Image": "p4m/ares:gone"}}
        with self.assertRaisesRegex(testenv.TestEnvError, "p4m/ares:gone"):
            self._ensure(Docker(), shared)

    def test_missing_requirements_dev_is_a_clear_error(self):
        (self.checkout / "requirements-dev.txt").unlink()
        with self.assertRaisesRegex(testenv.TestEnvError, "requirements-dev.txt"):
            self._ensure(Docker())


class AresSuiteRunTest(unittest.TestCase):
    def test_run_is_isolated_throwaway_and_labelled(self):
        checkout = Path(tempfile.gettempdir()).resolve() / "ws" / "ares"
        cmd = testenv.AresSuite(checkout).command("p4m-test-ares:abc")
        self.assertEqual(cmd[:3], ["docker", "run", "--rm"])
        self.assertEqual(cmd[cmd.index("--network") + 1], "none")
        self.assertIn(f"{checkout.as_posix()}:/code", cmd)
        self.assertIn(f"{testenv.LABEL}={testenv.norm(checkout)}", cmd)
        self.assertNotIn("--env-file", cmd)
        self.assertFalse(any("ANTHROPIC" in a or "SECRET" in a for a in cmd))
        self.assertEqual(cmd[cmd.index("p4m-test-ares:abc") + 1:][:3], ["python", "-m", "pytest"])
        self.assertIn("-rfE", cmd)
        self.assertIn("no:cacheprovider", cmd)

    def test_run_prepares_reports_notes_and_returns_pytests_exit_code(self):
        suite = testenv.AresSuite(Path(tempfile.gettempdir()) / "ares")
        said = []
        with mock.patch.object(suite, "prepare", return_value=("p4m-test-ares:abc", ["built p4m-test-ares:abc"])), \
                mock.patch.object(testenv.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
            self.assertEqual(suite.run(say=said.append), 1)
        self.assertEqual(said, ["built p4m-test-ares:abc"])
        self.assertEqual(run.call_args[0][0], suite.command("p4m-test-ares:abc"))
        self.assertIs(run.call_args[1]["stdin"], subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()
