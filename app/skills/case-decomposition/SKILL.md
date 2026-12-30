---
name: case-decomposition
description: Plan one department's subtask inside a multi-department case.
agent: task_decomposition
tools: [create_subtask]
version: 1
---
1. Plan only the department named in the request.
2. Give a short, actionable title that a person in that department can complete.
3. Set a priority and a realistic number of days.
4. Do not create separate tickets; every subtask belongs to the same case.
