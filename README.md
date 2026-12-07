# Hotel Manager

A program that runs a small 20-room hotel by itself through the hotel system's API.
Guests book, cancel, arrive, leave and send messages; the program decides what to do.

One file, plain Python 3, no extra packages.

## Run it

```bash
HOTEL_KEY=your_key python3 hotel.py run
```

It waits for a day to start, runs it, and when the day ends it resets and waits for the next one.

Call the API by hand:

```bash
HOTEL_KEY=your_key python3 hotel.py call GET /rooms
HOTEL_KEY=your_key python3 hotel.py call POST /assign '{"booking_id":"B1","room":101}'
```

## What it does every 2 seconds

1. Reads the rooms, the booking report and new events.
2. **Rooms** – gives every arriving guest a free, clean room that suits them.
   It filters rooms (empty, clean, big enough, right floor, not closed) and then
   picks the lowest score: smallest room that fits first, and a small penalty on
   floor 1 so ground-floor rooms stay free for step-free guests.
   Rooms are held in memory for guests arriving within the hour, and only sent to
   the API when the guest arrives, so nobody is moved without a reason.
3. **Comments** – reads booking comments (floor wishes, step-free needs, extra people).
4. **Cleaning** – sends the 2 cleaners to empty dirty rooms: closed rooms first, then
   rooms close to the 4-hour limit, then rooms needed by arriving guests.
   Never into a room where a guest is staying.
5. **Messages** – picks the topics, replies once, sets escalate only for refunds or
   safety, never promises money, and sends the repair person for broken things
   (safety jobs first).
6. **Notice** – reads common notices automatically; anything unclear is flagged for a person.

## Changing it while it runs: `overrides.json`

The program re-reads this file every loop, so you can steer it without restarting:

```json
{
  "blocked_floors": [4],
  "blocked_rooms": [103, 203],
  "blocked_until": "17:54",
  "evacuate": true,
  "max_cleaners": 1,
  "no_clean_rooms": [],
  "repair_rooms": [],
  "prefs": {"B123": {"floors_ok": [1, 2]}},
  "msg": {"M105": {"topics": ["question"], "escalate": false, "repair": false}}
}
```

With `HOLD_SECONDS=90`, new messages wait up to 90 seconds so a person can correct
the topics in `"msg"` before the reply is sent.

## Safe against an unreliable API

- Max 4 requests a second; retries on errors and timeouts.
- Duplicate events are skipped by event ID.
- Answered messages are saved to `state.json`, so a restart never replies twice.
- Failed replies are retried on the next loop.

## Tests

```bash
python3 tests/test_rules.py   # comment, message and notice reading
python3 tests/sim_day.py      # a full simulated day against a fake API
```
