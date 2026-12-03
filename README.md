# ham-quiz-mcp

Daily spaced-repetition quizzes for the US amateur radio license exams, served over MCP (Streamable HTTP at
`/mcp`) so you can study in a Claude chat. Technician is the default; General is also included.

- **Daily quiz:** questions that are due come first, then new questions spread across the exam's 35 groups.
- **Scheduling:** [FSRS](https://github.com/open-spaced-repetition/py-fsrs). A miss, or a right answer you
  guessed, comes back the next day. Nothing comes back later the same day. A study day starts at midnight in
  `HAMQUIZ_TZ` (default `America/New_York`).
- **Mock exams:** 35 questions, one per group, like the real exam. Passing is 26 of 35.
- **Progress:** an expected exam score and pass chance worked out from your recall of each question.
- **Storage:** SQLite on a Docker volume. Sign-in is single user, through OAuth 2.1 with PKCE and dynamic client
  registration, gated by a passphrase.

## Tools

Every tool takes `pool`: `technician` (default) or `general`. The pool in force on the current date is used.

| Tool | What it does |
|---|---|
| `daily_quiz(pool, count=10)` | Today's questions: due reviews first, then new ones spread across the 35 groups. No answers included. |
| `answer_question(question_id, answer, guessed=false, pool)` | Records an answer (A–D). Returns right/wrong, the correct answer, the reference and the next review date. |
| `start_mock_exam(pool)` | A 35-question practice exam, one question per group. No answers included. |
| `grade_mock_exam(exam_id, answers, pool)` | Grades `answers`: 35 letters in order (`-` for blank), or pairs like `1=B, 2=D`. Shows the score, pass or fail, and every miss. Misses are due in tomorrow's quiz. |
| `progress(pool)` | Questions seen, due today, accuracy (overall and last 7 days), streak, expected score, pass chance and the 5 weakest groups. |
| `get_figure(name, pool)` | An exam figure as a PNG, by name (`T-1`, `t-2.png`, `G7-1`) or by a question id that uses it. |
| `list_pools(pool)` | The pools included, their valid dates and which one is in force today. |

**Expected score:** each group counts as one question. For each question in a group, the chance of getting it
right is the FSRS recall probability now, plus a 1-in-4 guess on the rest. Unseen questions count as a pure
guess. The group's chance is the average over its questions. **Pass chance** is the probability of getting at
least 26 of the 35 right.

## Question pools

The pools are copied unchanged from
[russolsen/ham_radio_question_pool](https://github.com/russolsen/ham_radio_question_pool) at commit `6122699`:

| Pool | Valid |
|---|---|
| `technician-2026-2030` (409 questions, figures T-1 to T-3) | 2026-07-01 to 2030-06-30 |
| `general-2023-2027` (423 questions, figure G7-1) | 2023-07-01 to 2027-06-30 |

See [`pools/NOTICE.md`](pools/NOTICE.md) for the source and license (Apache-2.0). Progress is kept per pool, so
a new pool starts fresh. When a new pool is published, copy its files into `pools/` and add a line to
`POOL_DEFS` in `hamquiz/pools.py`. Outside a pool's dates, tools return an error rather than quiz you on a pool
that's no longer in force.

## Run it with Docker

```sh
cp .env.example .env    # then fill in PUBLIC_BASE_URL, ALLOWED_HOSTS and OAUTH_PASSPHRASE
docker compose up -d --build
curl http://localhost:8830/healthz       # {"ok": true, ...}
curl -i -X POST http://localhost:8830/mcp # 401 with a WWW-Authenticate header: /mcp needs a token
```

Compose publishes the port on the host's loopback only (`127.0.0.1:8830`) and restarts unless stopped. The
database and the OAuth store live on the `hamquiz-data` volume.

| Setting | Meaning |
|---|---|
| `PUBLIC_BASE_URL` | The https origin your tunnel serves, with no path, e.g. `https://ham.example.com`. Used as the OAuth issuer. |
| `ALLOWED_HOSTS` | `Host` values accepted on `/mcp`, comma separated: your tunnel hostname. `localhost:8830` and `127.0.0.1:8830` are always allowed. |
| `OAUTH_PASSPHRASE` | What you type on the sign-in page when you connect Claude. 12+ characters. |
| `HAMQUIZ_TZ` | The time zone a study day follows. |

To run the tests: `docker build --target test -t ham-quiz-mcp:test . && docker run --rm ham-quiz-mcp:test`

## Cloudflare Tunnel route

Add a public hostname to your tunnel, e.g. `ham.example.com`, with service **`http://localhost:8830`**. Put
that hostname in `PUBLIC_BASE_URL` (as `https://ham.example.com`) and `ALLOWED_HOSTS`, then restart the
container with `docker compose up -d`.

Don't put Cloudflare Access in front of it. Claude reaches `/mcp`, `/register`, `/authorize`, `/token` and
`/.well-known/*` directly, and the server's own OAuth protects `/mcp`. `/healthz` is open.

## Add it to Claude.ai as a custom connector

1. In Claude, go to **Settings → Connectors → Add custom connector**.
2. Enter a name (e.g. "Ham quiz") and the URL `https://ham.example.com/mcp`. Leave the OAuth client fields
   empty; Claude registers itself.
3. Click **Connect**. A sign-in page from this server opens. Type your passphrase and choose **Allow**.
4. In a chat, ask "give me today's ham quiz" or "start a technician mock exam".

Sign-in throttling: three wrong passphrases end that sign-in; five wrong passphrases from one address, or 100
overall, within 15 minutes block further tries. Access tokens last an hour and refresh tokens rotate on every
use. Only token hashes are stored.

## License

The code is MIT licensed (see [`LICENSE`](LICENSE)). The question pools in `pools/` keep their own Apache-2.0
notice.
