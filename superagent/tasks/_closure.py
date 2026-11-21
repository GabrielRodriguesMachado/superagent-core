def close_page_task(db, task_id, now):
    db.execute(
        """UPDATE tasks SET closed_at = ?, closed_reason = 'closed', pr_read_pending = 0
           WHERE id = ? AND closed_at IS NULL""",
        (now.isoformat(), task_id),
    )
