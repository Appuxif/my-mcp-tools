"""Shared conversation storage, sequence allocation and delivery receipts.

The legacy messages table retains its direct-recipient/status columns for
compatible direct-message clients. Group rows use status='group' and the
author as a storage-only recipient; actual recipients live in receipts.
The delivery projection is used by all inboxes and the PUSH dispatcher.
"""
from __future__ import annotations

import json
import uuid

MAX_MEMBERS = 32

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS conversations (
        conversation_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK(kind IN ('direct','group')),
        name TEXT NOT NULL DEFAULT '',
        team_id TEXT REFERENCES teams(team_id),
        direct_key TEXT UNIQUE,
        created_by TEXT REFERENCES agents(agent_id) ON DELETE SET NULL,
        created_at REAL NOT NULL,
        last_sequence INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS conversation_members (
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
        agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
        joined_at REAL NOT NULL,
        PRIMARY KEY(conversation_id,agent_id)
    )""",
    """CREATE INDEX IF NOT EXISTS conversation_members_agent
       ON conversation_members(agent_id,conversation_id)""",
    """CREATE TABLE IF NOT EXISTS message_receipts (
        message_id TEXT NOT NULL REFERENCES messages(message_id) ON DELETE CASCADE,
        recipient_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
        status TEXT NOT NULL CHECK(status IN ('pending','acknowledged')),
        acknowledged_at REAL,
        PRIMARY KEY(message_id,recipient_id)
    )""",
    """CREATE INDEX IF NOT EXISTS receipt_inbox
       ON message_receipts(recipient_id,status,message_id)""",
)

VIEWS = (
    """CREATE VIEW IF NOT EXISTS delivery_messages AS
       SELECT m.rowid AS rowid,m.message_id,m.sender_id,r.recipient_id,m.body,
              m.task_id,m.client_message_id,m.created_at,r.acknowledged_at,r.status,
              m.deliver_at,m.delay_seconds,m.conversation_id,m.sequence,
              c.kind AS conversation_kind,c.name AS conversation_name
       FROM message_receipts r JOIN messages m ON m.message_id=r.message_id
       JOIN conversations c ON c.conversation_id=m.conversation_id
       WHERE r.withdrawn_at IS NULL""",
    """CREATE VIEW IF NOT EXISTS eligible_deliveries AS
       SELECT d.* FROM delivery_messages d JOIN conversations c
         ON c.conversation_id=d.conversation_id
       WHERE (c.kind='direct' AND EXISTS (
         SELECT 1 FROM agent_teams src JOIN agent_teams dst ON src.team_id=dst.team_id
         WHERE src.agent_id=d.sender_id AND dst.agent_id=d.recipient_id
       )) OR (c.kind='group' AND EXISTS (
         SELECT 1 FROM conversation_members cm JOIN agent_teams t ON t.agent_id=cm.agent_id
         WHERE cm.conversation_id=c.conversation_id AND cm.agent_id=d.recipient_id
           AND t.team_id=c.team_id
       ))""",
)

# Legacy direct receipt columns are mirrored transactionally, including ACK
# and scheduled promotion. Group delivery status is stored only in receipts.
TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS direct_receipt_insert AFTER INSERT ON messages
       WHEN NEW.status IN ('pending','acknowledged')
       BEGIN
         INSERT INTO message_receipts(message_id,recipient_id,status,acknowledged_at)
         VALUES(NEW.message_id,NEW.recipient_id,NEW.status,NEW.acknowledged_at);
       END""",
    """CREATE TRIGGER IF NOT EXISTS direct_receipt_update AFTER UPDATE OF status,acknowledged_at ON messages
       WHEN NEW.status!='group'
       BEGIN
         DELETE FROM message_receipts WHERE message_id=NEW.message_id;
         INSERT INTO message_receipts(message_id,recipient_id,status,acknowledged_at)
         SELECT NEW.message_id,NEW.recipient_id,NEW.status,NEW.acknowledged_at
         WHERE NEW.status IN ('pending','acknowledged');
       END""",
)


class ConversationsMixin:
    def _init_conversations(self):
        """Additive, transactional migration; never rewrite message IDs or ACKs."""
        with self.lock, self.db:
            # Explicit transaction includes schema and backfill, even on a new DB.
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            for statement in SCHEMA:
                self.db.execute(statement)
            columns = {r["name"] for r in self.db.execute("PRAGMA table_info(messages)")}
            if "conversation_id" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN conversation_id TEXT "
                                "REFERENCES conversations(conversation_id) ON DELETE CASCADE")
            if "sequence" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN sequence INTEGER")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS message_sequence "
                            "ON messages(conversation_id,sequence) WHERE sequence IS NOT NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS conversation_message_time "
                            "ON messages(conversation_id,created_at)")
            # Also supports opening a database created by an earlier
            # development revision of this feature.
            if "recipient_count" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN recipient_count INTEGER")
                self.db.execute(
                    "UPDATE messages SET recipient_count=(SELECT count(*) FROM message_receipts "
                    "WHERE message_id=messages.message_id) WHERE status='group'")
            # Keep the aggregate independently of recipient identities:
            # deleting an agent cascades its receipts, not its past ACKs.
            if "group_acknowledged_count" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN group_acknowledged_count INTEGER NOT NULL DEFAULT 0")
                self.db.execute(
                    "UPDATE messages SET group_acknowledged_count=(SELECT count(*) FROM message_receipts "
                    "WHERE message_id=messages.message_id AND status='acknowledged') WHERE status='group'")
            receipt_columns = {r["name"] for r in self.db.execute("PRAGMA table_info(message_receipts)")}
            if "withdrawn_at" not in receipt_columns:
                self.db.execute("ALTER TABLE message_receipts ADD COLUMN withdrawn_at REAL")
            self.db.execute("CREATE INDEX IF NOT EXISTS receipts_pending ON message_receipts(status,recipient_id,message_id) "
                            "WHERE withdrawn_at IS NULL")
            # Rebuild the projections atomically if upgrading the prototype.
            if not self.db.execute("SELECT 1 FROM migrations WHERE name='conversation_receipts_v2'").fetchone():
                self.db.execute("DROP VIEW IF EXISTS eligible_deliveries")
                self.db.execute("DROP VIEW IF EXISTS delivery_messages")
                self.db.execute("INSERT INTO migrations(name) VALUES('conversation_receipts_v2')")
            for statement in (*VIEWS, *TRIGGERS):
                self.db.execute(statement)
            if not self.db.execute("SELECT 1 FROM migrations WHERE name='conversations_v1'").fetchone():
                for row in self.db.execute(
                    "SELECT message_id FROM messages WHERE conversation_id IS NULL "
                    "ORDER BY created_at,rowid"
                ).fetchall():
                    self._attach_direct_message(row["message_id"])
                self.db.execute(
                    "INSERT OR IGNORE INTO message_receipts(message_id,recipient_id,status,acknowledged_at) "
                    "SELECT message_id,recipient_id,status,acknowledged_at FROM messages "
                    "WHERE status IN ('pending','acknowledged')")
                self.db.execute("INSERT INTO migrations(name) VALUES('conversations_v1')")

    def _direct_room(self, first, second, stamp):
        members = sorted({first, second})
        key = json.dumps(members, separators=(",", ":"))
        row = self.db.execute("SELECT conversation_id FROM conversations WHERE direct_key=?",
                              (key,)).fetchone()
        if row:
            return row[0]
        cid = str(uuid.uuid4())
        self.db.execute("INSERT INTO conversations(conversation_id,kind,direct_key,created_by,created_at) "
                        "VALUES(?,'direct',?,?,?)", (cid,key,first,stamp))
        self.db.executemany("INSERT INTO conversation_members VALUES(?,?,?)",
                            [(cid, aid, stamp) for aid in members])
        return cid

    def _next_sequence(self, cid):
        return self.db.execute(
            "UPDATE conversations SET last_sequence=last_sequence+1 WHERE conversation_id=? "
            "RETURNING last_sequence", (cid,)).fetchone()[0]

    def _attach_direct_message(self, mid):
        """Called inside the existing send/job/promotion transaction."""
        row = self.db.execute("SELECT * FROM messages WHERE message_id=?", (mid,)).fetchone()
        if row["status"] not in ("pending","acknowledged"):
            return
        cid = row["conversation_id"] or self._direct_room(
            row["sender_id"],row["recipient_id"],row["created_at"])
        sequence = row["sequence"]
        if sequence is None:
            sequence = self._next_sequence(cid)
        self.db.execute("UPDATE messages SET conversation_id=?,sequence=? WHERE message_id=?",
                        (cid,sequence,mid))

    def _room(self, agent_id, cid, *, admin=False):
        row = self.db.execute(
            "SELECT c.* FROM conversations c JOIN conversation_members cm "
            "ON cm.conversation_id=c.conversation_id WHERE c.conversation_id=? AND cm.agent_id=?",
            (cid,agent_id)).fetchone()
        if row is None:
            raise ValueError("Conversation not found")
        if not admin:
            if row["kind"] == "group":
                allowed = self.db.execute("SELECT 1 FROM agent_teams WHERE agent_id=? AND team_id=?",
                                          (agent_id,row["team_id"])).fetchone()
            else:
                members = json.loads(row["direct_key"])
                allowed = all(self._shared(agent_id,member) for member in members)
            if not allowed:
                raise ValueError("Conversation not found")
        return row

    def _room_members(self, cid):
        return [dict(r) for r in self.db.execute(
            "SELECT a.agent_id,a.name,a.kind,cm.joined_at FROM conversation_members cm "
            "JOIN agents a ON a.agent_id=cm.agent_id WHERE cm.conversation_id=? "
            "ORDER BY cm.joined_at,a.name,a.agent_id", (cid,))]

    def _room_summary(self, row, agent_id, *, admin=False):
        cid = row["conversation_id"]
        members = self._room_members(cid)
        peer = next((m for m in members if m["agent_id"] != agent_id), members[0])
        stamp = self._conversation_now() - self.message_ttl_seconds
        counts = self.db.execute(
            "SELECT count(*) AS message_count,max(created_at) AS last_message_at "
            "FROM messages WHERE conversation_id=? AND sequence IS NOT NULL AND created_at>?",
            (cid,stamp)).fetchone()
        pending = self.db.execute(
            "SELECT count(*) FROM "+("delivery_messages" if admin else "eligible_deliveries")+
            " WHERE conversation_id=? AND recipient_id=? AND status='pending' AND created_at>?",
            (cid,agent_id,stamp)).fetchone()[0]
        return {"conversation_id":cid,"kind":row["kind"],
                "name":row["name"] if row["kind"]=="group" else peer["name"],
                "team_id":row["team_id"],"created_at":row["created_at"],
                "members":members,"member_count":len(members),
                "last_sequence":row["last_sequence"],"message_count":counts["message_count"],
                "last_message_at":counts["last_message_at"],"pending_for_agent":pending}

    def _list_rooms(self, agent_id, *, admin=False, group_only=False):
        self._agent(agent_id)
        rows = self.db.execute(
            "SELECT c.* FROM conversations c JOIN conversation_members cm "
            "ON cm.conversation_id=c.conversation_id WHERE cm.agent_id=?"+
            (" AND c.kind='group'" if group_only else ""),(agent_id,)).fetchall()
        items=[]
        for row in rows:
            try:
                self._room(agent_id,row["conversation_id"],admin=admin)
            except ValueError:
                continue
            items.append(self._room_summary(row,agent_id,admin=admin))
        return sorted(items,key=lambda x:(x["last_message_at"] or x["created_at"],x["conversation_id"]),
                      reverse=True)

    def list_conversations(self, agent_id, token):
        with self.lock:
            self._activity(agent_id,token,polled=False,source="mcp")
            self.promote_scheduled()
            return {"items":self._list_rooms(agent_id)}

    def get_conversation(self, agent_id, token, conversation_id):
        with self.lock:
            self._activity(agent_id,token,polled=False,source="mcp")
            self.promote_scheduled()
            return self._room_summary(self._room(agent_id,conversation_id),agent_id)

    def _resolve_members(self, agent_id, members):
        if not isinstance(members,list) or not 1 <= len(members) <= MAX_MEMBERS:
            raise ValueError("Expected 1–32 member IDs or names")
        result = {agent_id}
        for item in members:
            if not isinstance(item,str) or not item or len(item)>200:
                raise ValueError("Invalid member")
            row = self.resolve(item)
            self._check_shared(agent_id,row["agent_id"])
            result.add(row["agent_id"])
        return result

    def create_conversation(self, agent_id, token, name, members, team_id=""):
        with self.lock:
            self._activity(agent_id,token,polled=False,source="mcp")
            if (not isinstance(name,str) or not 1 <= len(name.strip()) <= 200
                    or any(ord(c)<32 or ord(c)==127 for c in name)):
                raise ValueError("Conversation name must be 1–200 characters")
            with self.db:
                ids = self._resolve_members(agent_id,members)
                if not 2 <= len(ids) <= MAX_MEMBERS:
                    raise ValueError("A group needs 2–32 distinct participants")
                common = set.intersection(*({t["team_id"] for t in self._teams(aid)} for aid in ids))
                if team_id:
                    if team_id not in common:
                        raise ValueError("All participants must belong to the chosen team")
                elif common:
                    team_id = sorted(common)[0]
                else:
                    raise ValueError("All participants must share one team")
                cid,stamp = str(uuid.uuid4()),self._conversation_now()
                self.db.execute("INSERT INTO conversations(conversation_id,kind,name,team_id,created_by,created_at) "
                                "VALUES(?,'group',?,?,?,?)",(cid,name.strip(),team_id,agent_id,stamp))
                self.db.executemany("INSERT INTO conversation_members VALUES(?,?,?)",
                                    [(cid,aid,stamp) for aid in sorted(ids)])
                return self._room_summary(self._room(agent_id,cid),agent_id)

    def invite_members(self, agent_id, token, conversation_id, members):
        with self.lock:
            self._activity(agent_id,token,polled=False,source="mcp")
            with self.db:
                row = self._room(agent_id,conversation_id)
                if row["kind"] != "group":
                    raise ValueError("Cannot change a direct conversation")
                ids = self._resolve_members(agent_id,members)
                current = {m["agent_id"] for m in self._room_members(conversation_id)}
                if len(ids|current)>MAX_MEMBERS:
                    raise ValueError("At most 32 participants")
                for aid in ids:
                    if not self.db.execute("SELECT 1 FROM agent_teams WHERE agent_id=? AND team_id=?",
                                           (aid,row["team_id"])).fetchone():
                        raise ValueError("All participants must belong to the conversation team")
                self.db.executemany("INSERT OR IGNORE INTO conversation_members VALUES(?,?,?)",
                                    [(conversation_id,aid,self._conversation_now()) for aid in sorted(ids)])
                return self._room_summary(row,agent_id)

    def _leave_group(self, agent_id, cid):
        self.db.execute("UPDATE message_receipts SET withdrawn_at=? "
                        "WHERE recipient_id=? AND withdrawn_at IS NULL AND message_id IN "
                        "(SELECT message_id FROM messages WHERE conversation_id=?)",
                        (self._conversation_now(),agent_id,cid))
        self.db.execute("DELETE FROM conversation_members WHERE conversation_id=? AND agent_id=?",
                        (cid,agent_id))
        self.db.execute("DELETE FROM conversations WHERE conversation_id=? AND kind='group' "
                        "AND NOT EXISTS (SELECT 1 FROM conversation_members WHERE conversation_id=?)",(cid,cid))

    def leave_conversation(self, agent_id, token, conversation_id):
        with self.lock:
            self._activity(agent_id,token,polled=False,source="mcp")
            with self.db:
                row = self._room(agent_id,conversation_id)
                if row["kind"]!="group":
                    raise ValueError("Cannot leave a direct conversation")
                self._leave_group(agent_id,conversation_id)
                return {"conversation_id":conversation_id,"left":True}

    def _reconcile_group_memberships(self, agent_id):
        # Called only after the complete team assignment, never during its
        # intermediate DELETE/INSERT. Revoked agents need a fresh invitation.
        rooms = self.db.execute(
            "SELECT c.conversation_id FROM conversations c JOIN conversation_members cm "
            "ON cm.conversation_id=c.conversation_id WHERE cm.agent_id=? AND c.kind='group' "
            "AND NOT EXISTS (SELECT 1 FROM agent_teams t WHERE t.agent_id=cm.agent_id AND t.team_id=c.team_id)",
            (agent_id,)).fetchall()
        for row in rooms:
            self._leave_group(agent_id,row[0])

    def _remove_agent_rooms(self, agent_id):
        rows = self.db.execute(
            "SELECT c.conversation_id,c.kind FROM conversations c JOIN conversation_members cm "
            "ON cm.conversation_id=c.conversation_id WHERE cm.agent_id=?",(agent_id,)).fetchall()
        for row in rows:
            if row["kind"]=="group":
                self._leave_group(agent_id,row["conversation_id"])
            else:
                self.db.execute("DELETE FROM conversations WHERE conversation_id=?",(row["conversation_id"],))

    def send_conversation_message(self, agent_id, token, conversation_id, body,
                                  task_id="",client_message_id="", *, source="mcp"):
        # Legacy direct send keeps scheduling/idempotency/ACK behavior.
        with self.lock:
            self._activity(agent_id,token,polled=False,source=source)
            body = body.strip()
            if not body or len(body)>16000 or len(task_id)>128 or len(client_message_id)>128:
                raise ValueError("Invalid message length or identifier")
            room = self._room(agent_id,conversation_id)
            if room["kind"]=="direct":
                peer = next((m["agent_id"] for m in self._room_members(conversation_id)
                             if m["agent_id"]!=agent_id),agent_id)
                result = self.send(agent_id,token,peer,body,task_id,client_message_id,source=source)
                sequence=self.db.execute("SELECT sequence FROM messages WHERE message_id=?",
                                         (result["message_id"],)).fetchone()[0]
                return {**result,"conversation_id":conversation_id,"sequence":sequence}
            with self.db:
                stamp=self._conversation_now()
                self.db.execute("DELETE FROM messages WHERE (status='scheduled' AND deliver_at<=?1) "
                                "OR (status!='scheduled' AND created_at<=?1)",(stamp-self.message_ttl_seconds,))
                if client_message_id:
                    old = self.db.execute(
                        "SELECT * FROM messages WHERE sender_id=? AND client_message_id=?",
                        (agent_id,client_message_id)).fetchone()
                    if old:
                        if (old["conversation_id"]!=conversation_id or old["status"]!="group"
                            or old["body"]!=body or old["task_id"]!=task_id):
                            raise ValueError("Idempotency key reused with different message")
                        return {"message_id":old["message_id"],"conversation_id":conversation_id,
                                "sequence":old["sequence"],"duplicate":True}
                recipients=[m["agent_id"] for m in self._room_members(conversation_id)
                            if m["agent_id"]!=agent_id]
                mid=str(uuid.uuid4())
                seq=self._next_sequence(conversation_id)
                self.db.execute(
                    "INSERT INTO messages(message_id,sender_id,recipient_id,body,task_id,"
                    "client_message_id,created_at,status,conversation_id,sequence,recipient_count) "
                    "VALUES(?,?,?,?,?,?,?,'group',?,?,?)",
                    (mid,agent_id,agent_id,body,task_id,client_message_id or None,stamp,conversation_id,seq,len(recipients)))
                self.db.executemany("INSERT INTO message_receipts(message_id,recipient_id,status) "
                                    "VALUES(?,?,'pending')",[(mid,aid) for aid in recipients])
                return {"message_id":mid,"conversation_id":conversation_id,"sequence":seq,
                        "duplicate":False}

    def _history(self, agent_id, cid, *, before=None, after=None, limit=30, admin=False):
        if type(limit) is not int or not 1<=limit<=50:
            raise ValueError("Conversation page size must be 1..50")
        if before is not None and after is not None:
            raise ValueError("Use before or after, not both")
        for cursor in (before,after):
            if cursor is not None and (type(cursor) is not int or not 0<=cursor<2**63):
                raise ValueError("Invalid sequence cursor")
        row=self._room(agent_id,cid,admin=admin)
        where="m.conversation_id=? AND m.sequence IS NOT NULL AND m.created_at>?"
        args=[cid,self._conversation_now()-self.message_ttl_seconds]
        if before is not None:
            where+=" AND m.sequence<?";args.append(before)
        if after is not None:
            where+=" AND m.sequence>?";args.append(after)
        descending=after is None
        rows=self.db.execute(
            "SELECT m.message_id,m.sender_id,a.name AS sender_name,m.body,m.task_id,m.created_at,"
            "m.sequence,m.recipient_count,m.group_acknowledged_count FROM messages m JOIN agents a ON a.agent_id=m.sender_id WHERE "+where+
            " ORDER BY m.sequence "+("DESC" if descending else "ASC")+" LIMIT ?",(*args,limit+1)).fetchall()
        more=len(rows)>limit
        page=rows[:limit]
        if descending:
            page=list(reversed(page))
        items=[]
        by_message={}
        if page:
            ids=[message["message_id"] for message in page]
            for receipt in self.db.execute(
                "SELECT message_id,recipient_id,status,acknowledged_at,withdrawn_at FROM message_receipts "
                "WHERE message_id IN ("+",".join("?" for _ in ids)+") ORDER BY recipient_id",ids):
                by_message.setdefault(receipt["message_id"],[]).append(receipt)
        for message in page:
            item=dict(message)
            receipts=by_message.get(item["message_id"],[])
            total=item.pop("recipient_count")
            group_acknowledged=item.pop("group_acknowledged_count")
            own=next((r for r in receipts if r["recipient_id"]==agent_id
                      and r["withdrawn_at"] is None),None)
            if item["sender_id"]==agent_id:
                total=len(receipts) if total is None else total
                acknowledged=(group_acknowledged if row["kind"]=="group" else
                              sum(r["status"]=="acknowledged" for r in receipts))
                pending=sum(r["status"]=="pending" and r["withdrawn_at"] is None for r in receipts)
                withdrawn=max(0,total-acknowledged-pending)
                item["delivery_counts"]={"total":total,"acknowledged":acknowledged,
                                         "pending":pending,"withdrawn":withdrawn}
                item["status"]=("pending" if pending else "acknowledged" if total and acknowledged==total
                                else "withdrawn" if withdrawn else "no_recipients")
                item["acknowledged_at"]=receipts[0]["acknowledged_at"] if row["kind"]=="direct" and receipts else None
            else:
                item["status"]=own["status"] if own else "history"
                item["acknowledged_at"]=own["acknowledged_at"] if own else None
            items.append(item)
        return {"conversation_id":cid,"kind":row["kind"],"items":items,"has_more":more,
                "next_cursor":(items[0 if descending else -1]["sequence"] if items and more else None)}

    def get_conversation_history(self, agent_id, token, conversation_id, *, before=None,after=None,limit=30):
        with self.lock:
            self._activity(agent_id,token,polled=False,source="mcp")
            self.promote_scheduled()
            return self._history(agent_id,conversation_id,before=before,after=after,limit=limit)

    def delivery_visible(self, agent_id, message_id):
        """Internal adapter check; no authentication bypass exposed as a tool."""
        with self.lock:
            return self.db.execute(
                "SELECT 1 FROM eligible_deliveries WHERE recipient_id=? AND message_id=? "
                "AND status='pending' AND created_at>?",
                (agent_id,message_id,self._conversation_now()-self.message_ttl_seconds)).fetchone() is not None

    def _group_hud_activity(self, agent_id, cutoff):
        # Scope all metadata to current membership. The HUD counts outgoing
        # group posts once, not once per recipient; historical invitations
        # without a receipt are not incoming deliveries.
        base = (
            " FROM messages m JOIN conversations c ON c.conversation_id=m.conversation_id "
            "JOIN conversation_members cm ON cm.conversation_id=c.conversation_id AND cm.agent_id=:aid "
            "JOIN agent_teams t ON t.agent_id=cm.agent_id AND t.team_id=c.team_id "
            "JOIN agents a ON a.agent_id=m.sender_id "
            "LEFT JOIN message_receipts r ON r.message_id=m.message_id AND r.recipient_id=:aid AND r.withdrawn_at IS NULL "
            "WHERE c.kind='group' AND m.created_at>:cutoff "
            "AND (m.sender_id=:aid OR r.recipient_id IS NOT NULL)"
        )
        args={"aid":agent_id,"cutoff":cutoff}
        projection=(
            "SELECT m.message_id,m.sender_id,a.name AS sender_name,c.name AS conversation_name,"
            "m.created_at,CASE WHEN m.sender_id=:aid THEN CASE WHEN EXISTS "
            "(SELECT 1 FROM message_receipts mr WHERE mr.message_id=m.message_id AND mr.status='pending' "
            "AND mr.withdrawn_at IS NULL) THEN 'pending' "
            "WHEN m.recipient_count=0 THEN 'no_recipients' "
            "WHEN m.recipient_count=m.group_acknowledged_count THEN 'acknowledged' "
            "ELSE 'withdrawn' END ELSE r.status END AS status"
        )
        order=" ORDER BY m.created_at DESC,m.rowid DESC "
        def select(suffix,limit):
            return [dict(r) for r in self.db.execute(projection+base+suffix+order+"LIMIT "+str(limit),args)]
        sent=self.db.execute("SELECT count(*)"+base+" AND m.sender_id=:aid",args).fetchone()[0]
        recent=select("",10)
        outgoing=select(" AND m.sender_id=:aid",1)
        incoming=select(" AND m.sender_id!=:aid",1)
        return {"sent_count":sent,"recent":recent,"last_outbound":outgoing[0] if outgoing else None,
                "last_inbound":incoming[0] if incoming else None}

    def dashboard_group_rooms(self, agent_id, token):
        with self.lock:
            self.dashboard_auth(agent_id,token,touch=False)
            return self._group_peer_rows(agent_id)

    def _group_peer_rows(self, agent_id, *, admin=False):
        return [{"peer_id":r["conversation_id"],"peer_name":r["name"],"peer_kind":"group",
                 "message_count":r["message_count"],"pending_for_agent":r["pending_for_agent"],
                 "last_message_at":r["last_message_at"] or r["created_at"],"member_count":r["member_count"]}
                for r in self._list_rooms(agent_id,admin=admin,group_only=True)]

    def _group_peer_history(self, agent_id,cid,*,before="",limit=30,admin=False):
        row=self._room(agent_id,cid,admin=admin)
        if row["kind"]!="group":
            raise ValueError("Conversation not found")
        cursor=None
        if before:
            found=self.db.execute("SELECT sequence FROM messages WHERE message_id=? "
                                  "AND conversation_id=? AND created_at>?",
                                  (before,cid,self._conversation_now()-self.message_ttl_seconds)).fetchone()
            if found is None:
                raise ValueError("Conversation cursor is invalid or expired")
            cursor=found[0]
        data=self._history(agent_id,cid,before=cursor,limit=limit,admin=admin)
        return {"agent_id":agent_id,"agent_name":self._agent(agent_id)["name"],
                "peer_id":cid,"peer_name":row["name"],"items":data["items"],
                "has_more":data["has_more"],
                "next_cursor":data["items"][0]["message_id"] if data["has_more"] else None}
