# Interfaces

PostgreSQL owns state and advisory locks; runtime orchestrates injected VK and WP adapters; adapters must fail closed on ambiguity and only create drafts. See spec.md for the full mandatory contract.
