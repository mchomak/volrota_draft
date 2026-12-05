window.STATE =
{
  "slug": "volrota-service",
  "dir": "2026-12-05-volrota-service--wip",
  "title": "Volrota Sync",
  "mode": "full",
  "depth": "normal",
  "polish": null,
  "tier": "T2",
  "briefFile": "2026-12-05-brief.md",
  "memoryFile": "AGENTS.md",
  "skillDir": "C:\\Users\\McHomak\\.agents\\skills\\autopilot",
  "startedAt": "2026-12-05T15:36:18+03:00",
  "updatedAt": "2026-12-06T01:09:39+03:00",
  "finishedAt": null,
  "stages": [
    {
      "id": "preflight",
      "status": "done"
    },
    {
      "id": "manifest",
      "status": "done"
    },
    {
      "id": "briefing",
      "status": "skipped"
    },
    {
      "id": "spec",
      "status": "done"
    },
    {
      "id": "plan",
      "status": "done"
    },
    {
      "id": "build",
      "status": "failed",
      "note": "Core implementation incomplete; VK completeness and WordPress writes remain blocked"
    },
    {
      "id": "review",
      "status": "done"
    },
    {
      "id": "final",
      "status": "failed"
    }
  ],
  "requirements": {
    "total": 408,
    "done": 0,
    "inTicket": 0,
    "inSpec": 408,
    "placeholder": 0,
    "deferred": 0,
    "dropped": 0
  },
  "tickets": [
    {
      "id": "01",
      "title": "Audit existing code and compatibility",
      "status": "in-progress",
      "wave": 1,
      "zone": "audit",
      "blockedBy": []
    },
    {
      "id": "02",
      "title": "Configuration, PostgreSQL schema, migrations and lock",
      "status": "pending",
      "wave": 2,
      "zone": "database",
      "blockedBy": [
        "01"
      ]
    },
    {
      "id": "03",
      "title": "Safe orchestration and scheduler",
      "status": "pending",
      "wave": 3,
      "zone": "runtime",
      "blockedBy": [
        "02"
      ]
    },
    {
      "id": "04",
      "title": "VK and WordPress integration and recovery",
      "status": "pending",
      "wave": 4,
      "zone": "adapters",
      "blockedBy": [
        "02",
        "03"
      ]
    },
    {
      "id": "05",
      "title": "Legacy migration with conflict reporting",
      "status": "pending",
      "wave": 5,
      "zone": "migration",
      "blockedBy": [
        "02"
      ]
    },
    {
      "id": "06",
      "title": "Docker, authentication, documentation and tests",
      "status": "pending",
      "wave": 6,
      "zone": "operations",
      "blockedBy": [
        "02",
        "03",
        "04",
        "05"
      ]
    }
  ],
  "singlePass": null,
  "tests": "119 passed with disposable PostgreSQL; Docker worker build and CLI help passed",
  "debt": {
    "placeholders": [],
    "assumptions": [],
    "emptyEnv": []
  },
  "additions": [],
  "coverage": null,
  "concerns": [
    "WordPress create remains blocked: duplicate check is not atomic against editorial changes",
    "VK inventory completeness not proved, checkpoint does not advance",
    "Photo mapping and recovery are incomplete",
    "Advisory lock loss can race a remote request",
    "Ubuntu live end-to-end remains untested"
  ],
  "reviewers": {
    "manifestSpec": null,
    "craft": null
  },
  "blind": {
    "status": "failed",
    "summary": "Core VK to WordPress transfer is not implemented; VK scan cannot yet report complete; reconcile is unavailable."
  }
}