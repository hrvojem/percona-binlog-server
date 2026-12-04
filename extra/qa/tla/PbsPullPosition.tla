--------------------------- MODULE PbsPullPosition ---------------------------
(***************************************************************************)
(* 'pull' in position replication mode against a changing source.         *)
(* Code: src/operations/collector_context.cpp (receive_binlog_events,      *)
(* open_connection_and_switch_to_replication,                              *)
(* process_artificial_rotate_event, process_rotate_or_stop_event),         *)
(* src/binsrv/storage.cpp, storage_core.cpp (open_binlog),                 *)
(* easymysql/connection.cpp.                                               *)
(*                                                                         *)
(* PBS side, as implemented:                                               *)
(*  - an empty storage dumps without a binlog name (the source's first     *)
(*    binlog); otherwise it dumps from the last stored binlog's name and   *)
(*    its flushed size;                                                    *)
(*  - an artificial ROTATE with a binlog open: the same name must come     *)
(*    with PBS's own position ("unexpected binlog position in artificial   *)
(*    rotate event" otherwise, and pull exits); another name closes the    *)
(*    open binlog and opens that one;                                      *)
(*  - an artificial ROTATE with no binlog open (after a restart):          *)
(*    open_binlog() appends to the name if it is the last stored binlog,   *)
(*    refuses ("cannot open an existing binlog that is not the latest one  *)
(*    for append") if it is an older one, and creates it otherwise;        *)
(*  - a FORMAT_DESCRIPTION sent for a dump that starts inside a binlog is  *)
(*    not stored (info only); every other event is buffered and flushed at *)
(*    transaction boundaries; a ROTATE or STOP in the stream is stored and *)
(*    closes the binlog;                                                   *)
(*  - a lost connection or EOF: discard the incomplete transaction, flush, *)
(*    keep the binlog open, reconnect; any other error exits (every ER     *)
(*    1236; ExitOnDumpError = FALSE models reconnecting instead);          *)
(*  - a kill loses the buffer and the open binlog; flushed data survives   *)
(*    (PbsStorage.tla checks how).                                         *)
(*                                                                         *)
(* Source side (MySQL): binlogs named by consecutive numbers; a dump by    *)
(* name and position, or from the first binlog without a name; ER 1236 for *)
(* a name not in the index or a position past the end; an artificial      *)
(* ROTATE first and at every switch to the next binlog. FLUSH LOGS (a      *)
(* ROTATE at the end, a new binlog), PURGE (never a binlog a dump reads,   *)
(* nor the current one), clean shutdown (STOP), crash (no closing event)   *)
(* and start-up (a new binlog). With LossyCrash (sync_binlog != 1) a crash *)
(* can lose the last binlog's trailing transactions, which a dump may      *)
(* already have sent. MaxResets: RESET BINARY LOGS AND GTIDS, numbering    *)
(* from 1 again.                                                           *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    MaxTrx, MaxFiles, MaxRestarts, MaxCrashes, MaxResets,
    MaxKills, MaxDrops,
    LossyCrash,       \* sync_binlog != 1 on the source
    ExitOnDumpError   \* TRUE = current code

Range(s) == {s[i] : i \in DOMAIN s}
Max(S) == CHOOSE x \in S : \A y \in S : y <= x
Ev(k, id) == [k |-> k, id |-> id]
FDE == Ev("fde", 0)

VARIABLES
    \* source
    sFiles,     \* every binlog ever written: [name, ev]; sFirst.. are live
    sFirst,     \* the oldest binlog not purged (and not reset away)
    sUp, nextId, restarts, crashes, resets,
    \* PBS
    stored,     \* the storage's binlogs: [name, ev] (flushed events)
    open,       \* the name of the binlog open for writing, 0 if none
    buf,        \* buffered events of the open binlog
    st,         \* "idle" | "stream" | "exited"
    cf, cp,     \* dump cursor: binlog index in sFiles, next event index
    pre,        \* TRUE: the artificial ROTATE for (cf, cp) is next
    kills, drops, why

vars == <<sFiles, sFirst, sUp, nextId, restarts, crashes, resets,
          stored, open, buf, st, cf, cp, pre, kills, drops, why>>
srcVars == <<sFiles, sFirst, sUp, nextId, restarts, crashes, resets>>
pbsVars == <<stored, open, buf, st, cf, cp, pre, kills, drops, why>>

LastName == sFiles[Len(sFiles)].name
Live == sFirst..Len(sFiles)
LiveWith(n) == {i \in Live : sFiles[i].name = n}

Init ==
    /\ sFiles = <<[name |-> 1, ev |-> <<FDE>>]>>
    /\ sFirst = 1 /\ sUp = TRUE /\ nextId = 1
    /\ restarts = 0 /\ crashes = 0 /\ resets = 0
    /\ stored = <<>> /\ open = 0 /\ buf = <<>> /\ st = "idle"
    /\ cf = 0 /\ cp = 0 /\ pre = FALSE /\ kills = 0 /\ drops = 0
    /\ why = ""

-----------------------------------------------------------------------------
(* Source.                                                                 *)

AppendToLast(evs) ==
    [sFiles EXCEPT ![Len(sFiles)].ev = @ \o evs]
NewBinlog(files, name) == Append(files, [name |-> name, ev |-> <<FDE>>])

Commit ==
    /\ sUp /\ nextId <= MaxTrx
    /\ sFiles' = AppendToLast(<<Ev("b", nextId), Ev("e", nextId)>>)
    /\ nextId' = nextId + 1
    /\ UNCHANGED <<sFirst, sUp, restarts, crashes, resets>>
    /\ UNCHANGED pbsVars

FlushLogs ==
    /\ sUp /\ Len(sFiles) < MaxFiles
    /\ sFiles' = NewBinlog(AppendToLast(<<Ev("rot", 0)>>), LastName + 1)
    /\ UNCHANGED <<sFirst, sUp, nextId, restarts, crashes, resets>>
    /\ UNCHANGED pbsVars

PurgeLogs ==
    /\ sUp /\ sFirst < Len(sFiles)
    /\ st = "stream" => sFirst < cf
    /\ sFirst' = sFirst + 1
    /\ UNCHANGED <<sFiles, sUp, nextId, restarts, crashes, resets>>
    /\ UNCHANGED pbsVars

Shutdown ==
    /\ sUp /\ restarts < MaxRestarts /\ Len(sFiles) < MaxFiles
    /\ sFiles' = AppendToLast(<<Ev("stop", 0)>>)
    /\ sUp' = FALSE /\ restarts' = restarts + 1
    /\ UNCHANGED <<sFirst, nextId, crashes, resets>> /\ UNCHANGED pbsVars

\* the trailing transactions of the last binlog a crash may lose
LostTails ==
    LET ev == sFiles[Len(sFiles)].ev
        bounds == {k \in 1..Len(ev) : ev[k].k \in {"fde", "e"}}
    IN IF LossyCrash THEN bounds ELSE {Len(ev)}

Crash ==
    /\ sUp /\ crashes < MaxCrashes /\ Len(sFiles) < MaxFiles
    /\ \E keep \in LostTails :
         sFiles' = [sFiles EXCEPT ![Len(sFiles)].ev = SubSeq(@, 1, keep)]
    /\ sUp' = FALSE /\ crashes' = crashes + 1
    /\ UNCHANGED <<sFirst, nextId, restarts, resets>> /\ UNCHANGED pbsVars

StartUp ==
    /\ ~sUp
    /\ sUp' = TRUE
    /\ sFiles' = NewBinlog(sFiles, LastName + 1)
    /\ UNCHANGED <<sFirst, nextId, restarts, crashes, resets>>
    /\ UNCHANGED pbsVars

\* RESET BINARY LOGS AND GTIDS: every binlog goes, numbering restarts at 1
Reset ==
    /\ sUp /\ resets < MaxResets /\ Len(sFiles) < MaxFiles
    /\ st # "stream"
    /\ sFiles' = NewBinlog(sFiles, 1)
    /\ sFirst' = Len(sFiles) + 1
    /\ resets' = resets + 1
    /\ UNCHANGED <<sUp, nextId, restarts, crashes>> /\ UNCHANGED pbsVars

-----------------------------------------------------------------------------
(* PBS.                                                                    *)

StoredNames == {stored[i].name : i \in DOMAIN stored}
IdxOf(n) == CHOOSE i \in DOMAIN stored : stored[i].name = n
LastStored == stored[Len(stored)]
\* a boundary: after any event that does not open a transaction
LastBoundary(b) == IF \E j \in DOMAIN b : b[j].k # "b"
                   THEN Max({j \in DOMAIN b : b[j].k # "b"}) ELSE 0
\* PBS's position in the open binlog (next event index)
OpenPos == Len(stored[IdxOf(open)].ev) + Len(buf) + 1

\* flush the complete part of the buffer into the open binlog
FlushTo(n) ==
    LET i == IdxOf(n) IN
    [stored EXCEPT ![i].ev = @ \o SubSeq(buf, 1, LastBoundary(buf))]

Exit(reason) ==
    /\ st' = "exited" /\ why' = reason
    \* ~storage() flushes the complete transactions
    /\ stored' = IF open # 0 THEN FlushTo(open) ELSE stored
    /\ buf' = <<>>

\* connect and COM_BINLOG_DUMP
Dump ==
    /\ st = "idle" /\ sUp
    /\ IF stored = <<>>
       THEN /\ cf' = sFirst /\ cp' = 1 /\ pre' = TRUE /\ st' = "stream"
            /\ UNCHANGED <<stored, buf, why>>
       ELSE LET n == LastStored.name
                pos == Len(LastStored.ev) + 1
            IN IF LiveWith(n) = {}
               THEN IF ExitOnDumpError
                    THEN Exit("Could not find first log file name in binary log index file")
                         /\ UNCHANGED <<cf, cp, pre>>
                    ELSE UNCHANGED <<stored, buf, st, why, cf, cp, pre>>
               ELSE LET f == Max(LiveWith(n)) IN
                    IF pos > Len(sFiles[f].ev) + 1
                    THEN IF ExitOnDumpError
                         THEN Exit("requested position > file size")
                              /\ UNCHANGED <<cf, cp, pre>>
                         ELSE UNCHANGED <<stored, buf, st, why, cf, cp, pre>>
                    ELSE /\ cf' = f /\ cp' = pos /\ pre' = TRUE
                         /\ st' = "stream"
                         /\ UNCHANGED <<stored, buf, why>>
    /\ UNCHANGED <<open, kills, drops>> /\ UNCHANGED srcVars

\* process_artificial_rotate_event() for (sFiles[cf].name, cp)
ArtificialRotate ==
    /\ st = "stream" /\ sUp /\ pre
    /\ pre' = FALSE
    /\ LET n == sFiles[cf].name IN
       IF open # 0 /\ open = n
       THEN IF cp # OpenPos
            THEN Exit("unexpected binlog position in artificial rotate event")
                 /\ UNCHANGED open
            ELSE UNCHANGED <<stored, buf, st, why, open>>
       ELSE \* close the open binlog (flush), then open_binlog(n)
            LET s1 == IF open # 0 THEN FlushTo(open) ELSE stored IN
            IF n \in {s1[i].name : i \in DOMAIN s1}
            THEN IF n # s1[Len(s1)].name
                 THEN /\ st' = "exited"
                      /\ why' = "cannot open an existing binlog that is not the latest one for append"
                      /\ stored' = s1 /\ buf' = <<>> /\ open' = 0
                 ELSE /\ stored' = s1 /\ buf' = <<>> /\ open' = n
                      /\ UNCHANGED <<st, why>>
            ELSE /\ stored' = Append(s1, [name |-> n, ev |-> <<>>])
                 /\ buf' = <<>> /\ open' = n
                 /\ UNCHANGED <<st, why>>
    /\ UNCHANGED <<cf, cp, kills, drops>> /\ UNCHANGED srcVars

\* the next event of the dump
Receive ==
    /\ st = "stream" /\ sUp /\ ~pre
    /\ LET ev == sFiles[cf].ev IN
       IF cp <= Len(ev)
       THEN LET e == ev[cp] IN
            /\ cp' = cp + 1
            /\ UNCHANGED <<cf, pre>>
            /\ IF e.k = "fde" /\ cp > 1
               THEN UNCHANGED <<stored, buf, open>>   \* (never: FDE is first)
               ELSE IF e.k \in {"rot", "stop"}
               THEN \* stored, then the binlog is closed (flushed)
                    LET b2 == Append(buf, e) IN
                    /\ stored' = [stored EXCEPT ![IdxOf(open)].ev = @ \o b2]
                    /\ buf' = <<>> /\ open' = 0
               ELSE /\ buf' = Append(buf, e)
                    /\ UNCHANGED <<stored, open>>
       ELSE \* end of this binlog: on to the next one, if there is one
            /\ cf < Len(sFiles)
            /\ cf' = cf + 1 /\ cp' = 1 /\ pre' = TRUE
            /\ UNCHANGED <<stored, buf, open>>
    /\ UNCHANGED <<st, kills, drops, why>> /\ UNCHANGED srcVars

\* a dump that starts inside a binlog: the source sends the FDE first, as
\* info only, so PBS's stream position is not that of the FDE event; the
\* model starts such a dump at 'cp' directly (the FDE is not stored)

Checkpoint ==
    /\ open # 0 /\ LastBoundary(buf) > 0
    /\ stored' = FlushTo(open)
    /\ buf' = SubSeq(buf, LastBoundary(buf) + 1, Len(buf))
    /\ UNCHANGED <<open, st, cf, cp, pre, kills, drops, why>>
    /\ UNCHANGED srcVars

\* CR_SERVER_LOST / EOF: discard the incomplete transaction, flush, keep
\* the binlog open
Disconnect ==
    /\ st = "stream"
    /\ sUp => drops < MaxDrops
    /\ drops' = IF sUp THEN drops + 1 ELSE drops
    /\ stored' = IF open # 0 THEN FlushTo(open) ELSE stored
    /\ buf' = <<>> /\ st' = "idle"
    /\ UNCHANGED <<open, cf, cp, pre, kills, why>> /\ UNCHANGED srcVars

Kill ==
    /\ st # "exited" /\ kills < MaxKills
    /\ kills' = kills + 1
    /\ buf' = <<>> /\ open' = 0 /\ st' = "idle"
    /\ UNCHANGED <<stored, cf, cp, pre, drops, why>> /\ UNCHANGED srcVars

PbsNext == Dump \/ ArtificialRotate \/ Receive \/ Checkpoint \/ Disconnect
SrcNext == Commit \/ FlushLogs \/ PurgeLogs \/ Shutdown \/ Crash \/ StartUp
           \/ Reset
Next == PbsNext \/ SrcNext \/ Kill

Fairness ==
    /\ WF_vars(Dump) /\ WF_vars(ArtificialRotate) /\ WF_vars(Receive)
    /\ WF_vars(Checkpoint) /\ WF_vars(st = "stream" /\ ~sUp /\ Disconnect)
    /\ WF_vars(StartUp)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties.                                                             *)

\* every stored binlog is a byte-exact prefix of a source binlog of that
\* name (the one it was copied from)
StoredIsSourcePrefix ==
    \A i \in DOMAIN stored :
      \E f \in DOMAIN sFiles :
        /\ sFiles[f].name = stored[i].name
        /\ Len(stored[i].ev) <= Len(sFiles[f].ev)
        /\ stored[i].ev = SubSeq(sFiles[f].ev, 1, Len(stored[i].ev))

\* every stored binlog but the last is complete: the whole source binlog
StoredBinlogsComplete ==
    \A i \in 1..(Len(stored) - 1) :
      \E f \in DOMAIN sFiles :
        sFiles[f].name = stored[i].name /\ stored[i].ev = sFiles[f].ev

\* no transaction is stored twice
NoDuplicates ==
    LET ids == [i \in DOMAIN stored |->
                  {stored[i].ev[j].id : j \in {k \in DOMAIN stored[i].ev :
                                                 stored[i].ev[k].k = "e"}}]
        count == LET F[i \in 0..Len(stored)] ==
                       IF i = 0 THEN 0
                       ELSE F[i - 1] + Cardinality(
                              {k \in DOMAIN stored[i].ev :
                                 stored[i].ev[k].k = "e"})
                 IN F[Len(stored)]
    IN Cardinality(UNION {ids[i] : i \in DOMAIN stored}) = count

\* the source can never serve PBS's resume point again: its binlog is
\* purged or reset away, or shorter than what PBS stored (a lossy crash),
\* or holds different events (a reset reused the name)
Hopeless ==
    /\ stored # <<>>
    /\ LET n == LastStored.name IN
       \/ LiveWith(n) = {}
       \/ LET f == Max(LiveWith(n)) IN
            \/ Len(LastStored.ev) > Len(sFiles[f].ev)
            \/ LastStored.ev # SubSeq(sFiles[f].ev, 1, Len(LastStored.ev))

\* pull exits only when no position-based client could continue, judged
\* at the moment it exits (a later RESET can make an old name live again)
ExitOnlyWhenHopeless ==
    [][(st # "exited" /\ st' = "exited") => Hopeless]_vars

\* once the source stops changing, PBS holds all of every live binlog
\* from its first stored one on (or has a permanent reason not to)
CaughtUp ==
    \A f \in Live :
      (stored # <<>> /\ sFiles[f].name >= stored[1].name) =>
        \E i \in DOMAIN stored :
          stored[i].name = sFiles[f].name /\ stored[i].ev = sFiles[f].ev
CatchesUp == <>[](st = "exited" \/ Hopeless \/ CaughtUp)

=============================================================================
