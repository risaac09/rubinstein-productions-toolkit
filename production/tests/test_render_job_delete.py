"""
Tests for render_job_delete (rpresolve.render.delete_job), through the MCP server against the
shared Resolve fakes: one job goes by its id after a .drp snapshot, the queue is read back, and
nothing is deleted while a render runs, when the queue cannot be read or when it changed.

Run: /usr/bin/python3 -m unittest tests.test_render_job_delete
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import resolve_fakes as rf  # noqa: E402
import test_ported_tools as tpt  # noqa: E402
from test_reframe_apply import call  # noqa: E402
from rpresolve import snapshot, workflows  # noqa: E402

TOOL = "render_job_delete"


def job(n, **more):
    return {"JobId": f"job-{n}", "RenderJobName": f"Job {n}", "TimelineName": "Look [auto]",
            "TargetDir": "/renders", "OutputFilename": f"take{n}.mov", **more}


class TestRenderJobDelete(tpt.Base):
    def setUp(self):
        super().setUp()
        self.project.jobs = [job(1), job(2), job(3)]

    def ids(self): return [j["JobId"] for j in self.project.jobs]

    def test_one_job_goes_and_the_others_stay(self):
        dry, real = self.run_tool(TOOL, {"job_id": "job-2"})
        self.assertIn("would DELETE the render job 'Job 2' (job-2): timeline 'Look [auto]' to "
                      "/renders/take2.mov, status Ready; 2 other job(s) stay", dry["summary"])
        self.assertEqual((self.ids(), real["jobs_after"], real["results"][0]["ok"], real["leaks"],
                          real["exit_status"]), (["job-1", "job-3"], 2, True, [], 0))
        self.assertEqual(real["deleted"], {**job(2), "JobStatus": "Ready"})
        names = self.names()
        self.assertLess(names.index("ExportProject"), names.index("DeleteRenderJob"))
        self.assertEqual(self.journal(), ["started", "snapshot", "finished"])

    def test_refusals(self):
        with self.assertRaisesRegex(workflows.Refused, "no job.s. with the id 'job-9' among its 3"):
            call(TOOL, {"job_id": "job-9"}, self.resolve)
        for rendering in (True, None):  # None: it could not be read
            self.project.rendering = rendering
            with self.assertRaisesRegex(workflows.Refused, "a render is running"):
                call(TOOL, {"job_id": "job-2"}, self.resolve)
        self.project.rendering = False
        for answer in (None, [{"RenderJobName": "no id"}]):
            with mock.patch.object(rf.Project, "GetRenderJobList", lambda p: answer):
                with self.assertRaisesRegex(workflows.Refused, "queue could not be read"):
                    call(TOOL, {"job_id": "job-2"}, self.resolve)
        dry = call(TOOL, {"job_id": "job-2"}, self.resolve)
        real = {"job_id": "job-2", "dry_run": False, "plan_sha": dry["plan_sha"]}
        self.project.jobs.append(job(4))
        with self.assertRaisesRegex(workflows.Refused, "plan changed"):
            call(TOOL, real, self.resolve)
        self.project.jobs.pop()
        export = rf.ProjectManager.ExportProject

        def then(change):
            def answer(pm, name, path, *more):
                change()
                return export(pm, name, path, *more)
            return mock.patch.object(rf.ProjectManager, "ExportProject", answer)
        with then(lambda: self.project.jobs.append(job(4))):
            with self.assertRaisesRegex(workflows.Refused, "queue changed since the plan"):
                call(TOOL, real, self.resolve)
        self.project.jobs.pop()
        with then(lambda: setattr(self.project, "rendering", True)):
            with self.assertRaisesRegex(workflows.Refused, "a render is running"):
                call(TOOL, real, self.resolve)
        self.project.rendering, self.resolve.pm.export_fails = False, True
        with self.assertRaises(snapshot.SnapshotFailed):
            call(TOOL, real, self.resolve)
        self.assertNotIn("DeleteRenderJob", self.names())

    def test_the_queue_read_back_decides(self):
        deletes = rf.Project.DeleteRenderJob

        def run(answer, job_id="job-2"):
            with mock.patch.object(rf.Project, "DeleteRenderJob", answer):
                return self.run_tool(TOOL, {"job_id": job_id})[1]
        real = run(lambda p, j: True)
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        self.assertIn("it is still in the queue", real["summary"])
        self.assertNotIn("deleted", real)
        real = run(lambda p, j: deletes(p, j) and None)
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (True, 0))

        def renumbers(p, j):  # the names may be running numbers; that is no change to a job
            deletes(p, j)
            for n, x in enumerate(p.jobs, 1):
                x["RenderJobName"] = f"Job {n}"
            return True
        self.assertEqual(run(renumbers, "job-1")["exit_status"], 0)
        self.project.jobs = [job(1), job(2), job(3)]
        real = run(lambda p, j: deletes(p, j) and deletes(p, "job-3"))
        self.assertEqual((real["leaks"], real["exit_status"]), (["job-3"], 1))

        def dies(p, j):
            p.GetRenderJobList = lambda: None
            return True
        real = run(dies, "job-1")
        self.assertEqual((real["results"][0]["ok"], real["exit_status"]), (False, 1))
        self.assertIn("could not be read back", real["summary"])


if __name__ == "__main__":
    unittest.main()
