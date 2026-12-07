---------------------------- MODULE PbsListenerGtid ----------------------------
(***************************************************************************)
(* The replication listener of 'pull' in GTID mode (rewrite storage):      *)
(* auto-positioning replicas reading while the collector writes, with     *)
(* kills of 'pull' and dropped source connections (the restart rule since *)
(* the PBS-165 fix of 2026-12-07).                                         *)
(* Code: src/operations/sender_context.cpp                                 *)
(* (check_for_non_empty_and_validate_gtid: the first binlog whose          *)
(* added_gtids are not all in the replica's set, else the last one),       *)
(* sender_single_file_context.cpp (by_transaction blocks skip the          *)
(* transactions the replica has), storage_core.cpp (fetch_event_block:     *)
(* flushed data only; at its end the last binlog waits, any other is       *)
(* finished), collector_context.cpp (rewrite_and_process_binlog_event: a   *)
(* new binlog when the current one is full, at a transaction boundary;     *)
(* after a start or a reconnect the current binlog is continued),          *)
(* reader_context.cpp (resuming inside a non-empty binlog the generated    *)
(* preamble is info only; in a binlog holding only the magic it is         *)
(* written).                                                               *)
(*                                                                         *)
(* Collector: Begin / End buffer a transaction (GTID = its number);        *)
(* checkpoints flush up to the last transaction end or ROTATE; a full      *)
(* binlog is closed (ROTATE flushed) and then the next one created (magic  *)
(* only, its FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG buffered) in two    *)
(* steps, as the code does. A kill loses the buffer; the restarted pull    *)
(* continues the last binlog: preamble rewritten only if that binlog holds *)
(* just the magic; the source re-sends what was not flushed. A dropped     *)
(* source connection flushes complete transactions, drops the rest, and    *)
(* continues the same way.                                                 *)
(*                                                                         *)
(* Reader: one replica, starting with any GTID set (gaps, GTIDs PBS does   *)
(* not have yet); auto-positions, receives transactions it lacks, skips    *)
(* the others, adds what it receives to its set, may reconnect (and is     *)
(* reconnected when pull is killed).                                       *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS MaxBinlogs, MaxTrx, PerBinlog, MaxKills, MaxDrops, MaxReconnects,
          SplitRotation    \* FALSE: close + create as one step (no kill
                           \* between them; hides PBS-165)

Ev(k, id) == [k |-> k, id |-> id]
FDE == Ev("fde", 0)
PG == Ev("pg", 0)
ROT == Ev("rot", 0)
Max(S) == IF S = {} THEN 0 ELSE CHOOSE x \in S : \A y \in S : y <= x
Min(S) == CHOOSE x \in S : \A y \in S : x <= y
Range(s) == {s[i] : i \in DOMAIN s}

VARIABLES
    stored,     \* binlogs: sequences of flushed events
    buf,        \* the collector's unflushed events (of the last binlog)
    nextId,     \* the next transaction the source sends
    needNew,    \* the next binlog has to be created before more events
    fresh,      \* after a (re)start: the first transaction continues the
                \* current binlog without a rotation check (is_fresh())
    kills, drops,
    rd,         \* reader: "connect" | "preamble" | "main" | "error"
    rf, rp,     \* reader: binlog index, next event index
    rset,       \* the replica's GTID set (executed + received)
    rset0,      \* its initial set (ghost)
    got,        \* transactions received, in order
    cur,        \* the transaction being received (0: none)
    reconnects

vars == <<stored, buf, nextId, needNew, fresh, kills, drops, rd, rf, rp,
          rset, rset0, got, cur, reconnects>>
wVars == <<stored, buf, nextId, needNew, fresh, kills, drops>>
rVars == <<rd, rf, rp, rset, rset0, got, cur, reconnects>>

Init ==
    /\ stored = <<>> /\ buf = <<>> /\ nextId = 1 /\ needNew = TRUE
    /\ fresh = FALSE
    /\ kills = 0 /\ drops = 0
    /\ rd = "connect" /\ rf = 0 /\ rp = 0
    /\ rset0 \in SUBSET (1..MaxTrx) /\ rset = rset0
    /\ got = <<>> /\ cur = 0 /\ reconnects = 0

-----------------------------------------------------------------------------
(* Collector.                                                              *)

Last == Len(stored)
Ends(s) == {s[k].id : k \in {j \in DOMAIN s : s[j].k = "e"}}
TrxIn(s) == Cardinality({k \in DOMAIN s : s[k].k = "e"})
InTrx(b) == Len(b) > 0 /\ b[Len(b)].k = "b"
Full == Last > 0 /\ TrxIn(stored[Last]) + TrxIn(buf) >= PerBinlog
Bounds(b) == {k \in DOMAIN b : b[k].k \in {"e", "rot"}}
Flushable(b) == Max(Bounds(b))
FlushedIds == UNION {Ends(stored[i]) : i \in DOMAIN stored}
LastFlushedId == Max(FlushedIds)

Begin ==
    /\ ~needNew /\ nextId <= MaxTrx /\ ~InTrx(buf)
    \* a full binlog rotates first, except for the first transaction after
    \* a (re)start
    /\ ~(Full /\ Last < MaxBinlogs /\ ~fresh)
    /\ buf' = Append(buf, Ev("b", nextId))
    /\ fresh' = FALSE
    /\ UNCHANGED <<stored, nextId, needNew, kills, drops>> /\ UNCHANGED rVars

End ==
    /\ InTrx(buf)
    /\ buf' = Append(buf, Ev("e", nextId))
    /\ nextId' = nextId + 1
    /\ UNCHANGED <<stored, needNew, fresh, kills, drops>> /\ UNCHANGED rVars

Checkpoint ==
    /\ Last > 0
    /\ \E k \in Bounds(buf) :
         /\ stored' = [stored EXCEPT ![Last] = @ \o SubSeq(buf, 1, k)]
         /\ buf' = SubSeq(buf, k + 1, Len(buf))
    /\ UNCHANGED <<nextId, needNew, fresh, kills, drops>> /\ UNCHANGED rVars

\* the generated ROTATE: flushed with the buffer, the binlog closed
CloseFull ==
    /\ SplitRotation /\ ~fresh
    /\ ~needNew /\ Full /\ Last < MaxBinlogs /\ ~InTrx(buf)
    /\ stored' = [stored EXCEPT ![Last] = @ \o buf \o <<ROT>>]
    /\ buf' = <<>>
    /\ needNew' = TRUE
    /\ UNCHANGED <<nextId, fresh, kills, drops>> /\ UNCHANGED rVars

\* the generated artificial ROTATE: open_binlog() creates the next binlog
CreateNext ==
    /\ needNew /\ nextId <= MaxTrx /\ Last < MaxBinlogs
    /\ stored' = Append(stored, <<>>)
    /\ buf' = <<FDE, PG>>
    /\ needNew' = FALSE
    /\ UNCHANGED <<nextId, fresh, kills, drops>> /\ UNCHANGED rVars

\* without SplitRotation, closing and creating are one step
CloseAndCreate ==
    /\ ~SplitRotation /\ ~fresh
    /\ ~needNew /\ Full /\ Last < MaxBinlogs /\ ~InTrx(buf)
    /\ nextId <= MaxTrx
    /\ stored' = Append([stored EXCEPT ![Last] = @ \o buf \o <<ROT>>], <<>>)
    /\ buf' = <<FDE, PG>>
    /\ UNCHANGED <<nextId, needNew, fresh, kills, drops>> /\ UNCHANGED rVars

Kill ==
    /\ kills < MaxKills
    /\ kills' = kills + 1
    /\ fresh' = TRUE
    /\ UNCHANGED <<stored, drops>>
    \* since the PBS-165 fix (upstream cb2e46c / aaa11e9) a new process
    \* starts the next binlog when the last one has events, as MySQL does
    \* after a restart, and continues it only when it holds just the magic
    \* (before the fix it continued the last binlog in every case, behind
    \* its ROTATE when the kill came between closing and creating)
    /\ LET st == stored IN
         /\ needNew' = (st = <<>> \/ st[Len(st)] # <<>>)
         /\ buf' = IF st # <<>> /\ st[Len(st)] = <<>> THEN <<FDE, PG>>
                   ELSE <<>>
         /\ nextId' = Max(UNION {Ends(st[i]) : i \in DOMAIN st}) + 1
    \* the listener goes down with pull: the replica reconnects
    /\ rd' = IF rd = "error" THEN "error" ELSE "connect"
    /\ cur' = 0
    /\ UNCHANGED <<rf, rp, rset, rset0, got, reconnects>>

\* a dropped source connection: complete transactions flushed, the rest
\* dropped, then continued as above
Drop ==
    /\ drops < MaxDrops /\ Last > 0 /\ ~needNew
    /\ drops' = drops + 1
    /\ fresh' = TRUE
    /\ LET st == [stored EXCEPT ![Last] = @ \o
                    SubSeq(buf, 1, Flushable(buf))]
       IN /\ stored' = st
          /\ needNew' = FALSE
          /\ buf' = IF st[Len(st)] = <<>> THEN <<FDE, PG>> ELSE <<>>
          /\ nextId' = Max(UNION {Ends(st[i]) : i \in DOMAIN st}) + 1
    /\ UNCHANGED kills /\ UNCHANGED rVars

-----------------------------------------------------------------------------
(* Reader.                                                                 *)

\* check_for_non_empty_and_validate_gtid() + auto-positioning
Connect ==
    /\ rd = "connect" /\ stored # <<>>
    /\ LET lacking == {i \in DOMAIN stored : ~(Ends(stored[i]) \subseteq rset)}
       IN rf' = IF lacking = {} THEN Last ELSE Min(lacking)
    /\ rp' = 1 /\ rd' = "preamble" /\ cur' = 0
    /\ UNCHANGED <<rset, rset0, got, reconnects>> /\ UNCHANGED wVars

Preamble ==
    /\ rd = "preamble"
    /\ LET v == stored[rf] IN
       \/ /\ Len(v) = 0 /\ rf < Last
          /\ rd' = "error" /\ UNCHANGED <<rp>>
       \/ /\ Len(v) = 1
          /\ rd' = "error" /\ UNCHANGED <<rp>>
       \/ /\ Len(v) >= 2
          /\ rd' = "main" /\ rp' = 3
    /\ UNCHANGED <<rf, rset, rset0, got, cur, reconnects>> /\ UNCHANGED wVars

Step ==
    /\ rd = "main"
    /\ LET v == stored[rf] IN
       IF rp <= Len(v)
       THEN LET e == v[rp] IN
            IF e.k = "b" /\ e.id \in rset
            THEN \* a transaction the replica has: skipped whole
                 /\ rp' = rp + 2
                 /\ UNCHANGED <<rd, rf, rset, got, cur>>
            ELSE IF e.k = "b"
            THEN /\ cur' = e.id /\ rp' = rp + 1
                 /\ UNCHANGED <<rd, rf, rset, got>>
            ELSE IF e.k = "e"
            THEN /\ got' = Append(got, e.id) /\ rset' = rset \cup {e.id}
                 /\ cur' = 0 /\ rp' = rp + 1
                 /\ UNCHANGED <<rd, rf>>
            ELSE /\ rp' = rp + 1                   \* fde / pg / rot
                 /\ UNCHANGED <<rd, rf, rset, got, cur>>
       ELSE /\ rf < Last                           \* finished binlog
            /\ rf' = rf + 1 /\ rp' = 1 /\ rd' = "preamble"
            /\ UNCHANGED <<rset, got, cur>>
    /\ UNCHANGED <<rset0, reconnects>> /\ UNCHANGED wVars

Reconnect ==
    /\ rd \in {"preamble", "main"} /\ reconnects < MaxReconnects
    /\ reconnects' = reconnects + 1
    /\ rd' = "connect" /\ cur' = 0
    /\ UNCHANGED <<rf, rp, rset, rset0, got>> /\ UNCHANGED wVars

Next == Begin \/ End \/ Checkpoint \/ CloseFull \/ CreateNext
        \/ CloseAndCreate \/ Kill \/ Drop
        \/ Connect \/ Preamble \/ Step \/ Reconnect

Fairness == /\ WF_vars(Connect) /\ WF_vars(Preamble) /\ WF_vars(Step)
            /\ WF_vars(Checkpoint) /\ WF_vars(End)
            /\ WF_vars(CreateNext)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties.                                                             *)

NoReaderError == rd # "error"

\* nothing follows a ROTATE inside a stored binlog (PBS-165)
NothingAfterRotate ==
    \A i \in DOMAIN stored : \A k \in DOMAIN stored[i] :
      stored[i][k].k = "rot" => k = Len(stored[i])

\* every transaction is stored once
StoredOnce ==
    LET count == LET F[i \in 0..Len(stored)] ==
                       IF i = 0 THEN 0 ELSE F[i - 1] + TrxIn(stored[i])
                 IN F[Len(stored)]
    IN Cardinality(FlushedIds) = count

\* the replica never gets a transaction twice, nor one it had
ExactlyOnce ==
    /\ \A i, j \in DOMAIN got : i # j => got[i] # got[j]
    /\ Range(got) \cap rset0 = {}

\* the replica never skips a stored transaction it lacked: every one that
\* precedes the last it received (in storage order) is in its set
StorageOrder == LET F[i \in 0..Len(stored)] ==
                      IF i = 0 THEN <<>>
                      ELSE F[i - 1] \o SelectSeq(stored[i],
                                         LAMBDA e : e.k = "e")
                IN F[Len(stored)]
NoGaps ==
    got # <<>> =>
      LET order == StorageOrder
          lastPos == CHOOSE p \in DOMAIN order :
                       order[p].id = got[Len(got)]
      IN \A p \in 1..lastPos : order[p].id \in rset

\* the replica ends up with every stored transaction
CatchesUp == <>[](rd = "error" \/ FlushedIds \subseteq rset)

=============================================================================
