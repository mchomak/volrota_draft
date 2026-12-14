window.STATE =
{
  "slug": "vk-api-migration",
  "dir": "2026-12-14-vk-api-migration--wip",
  "title": "Миграция чтения VK на API",
  "mode": "full",
  "depth": "normal",
  "polish": null,
  "tier": null,
  "briefFile": "2026-12-14-brief.md",
  "memoryFile": "AGENTS.md",
  "skillDir": "C:\\Users\\McHomak\\.agents\\skills\\autopilot",
  "startedAt": "2026-12-14T14:54:18+03:00",
  "updatedAt": "2026-12-14T16:53:06+03:00",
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
      "status": "done"
    },
    {
      "id": "review",
      "status": "done"
    },
    {
      "id": "final",
      "status": "failed",
      "note": "Внешняя приёмка не выполнена: нет разрешённого ключа и изолированного WordPress; Ubuntu не проверена"
    }
  ],
  "requirements": {
    "total": 18,
    "done": 0,
    "inTicket": 18,
    "inSpec": 0,
    "placeholder": 0,
    "deferred": 0,
    "dropped": 0
  },
  "tickets": [],
  "singlePass": null,
  "tests": "283 passed, 3 skipped; PostgreSQL, включая блокировки; Compose config и build прошли",
  "debt": {
    "placeholders": [],
    "assumptions": [],
    "emptyEnv": []
  },
  "additions": [],
  "coverage": {"found": 6, "fixed": 6, "deferred": 0},
  "concerns": [],
  "reviewers": {
    "manifestSpec": null,
    "craft": null
  },
  "blind": {"status": "partial", "reason": "Живой VK, Ubuntu и изолированный WordPress недоступны"}
}
