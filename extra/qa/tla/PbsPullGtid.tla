---------------------------- MODULE PbsPullGtid ----------------------------
(***************************************************************************)
(* 'pull' in GTID (rewrite) replication mode against a changing source.    *)
(* Code: src/operations/collector_context.cpp, pull_operation.cpp,         *)
(* easymysql/connection.cpp.                                               *)
(*                                                                         *)
(* PBS side, as implemented:                                               *)
(*  - an empty storage adopts the source's @@gtid_purged first;            *)
(*  - COM_BINLOG_DUMP_GTID with purged + stored GTIDs (flushed only);      *)
(*  - events go to a buffer; complete transactions are flushed at          *)
(*    checkpoints;                                                         *)
(*  - a lost connection (CR_SERVER_LOST) or EOF: discard the incomplete    *)
(*    transaction, flush, wait, reconnect;                                 *)
(*  - any other error while fetching (every ER 1236 the source sends)      *)
(*    is thrown out of receive_binlog_events(): ~storage flushes the       *)
(*    complete transactions and 'pull' exits. ExitOnDumpError = FALSE      *)
(*    models the alternative: treat it like a lost connection.             *)
(*  - a kill loses the buffer; flushed data survives (PbsStorage.tla).     *)
(*                                                                         *)
(* Source side, as MySQL does it (Binlog_sender, mysql_binlog_send):       *)
(*  - gtid_mode OFF / OFF_PERMISSIVE commit anonymous transactions,        *)
(*    ON_PERMISSIVE / ON commit GTID ones; gtid_mode moves one step;       *)
(*  - auto-position: ER 1236 unless gtid_mode = ON ("this server has      *)
(*    GTID_MODE = ON_PERMISSIVE instead of ON"), or if gtid_purged is not  *)
(*    a subset of the replica's set; otherwise start at the newest binlog  *)
(*    whose Previous_gtids is a subset of the replica's set, skip the      *)
(*    transactions the replica has, and fail with ER 1236 on reaching an   *)
(*    anonymous transaction;                                               *)
(*  - FLUSH LOGS, PURGE BINARY LOGS (never a file a dump thread reads, nor *)
(*    the current one), restart (new binlog on start-up).                  *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets, TLC

CONSTANTS
    MaxTrx,           \* transactions the source commits
    MaxFiles,         \* binlog files the source creates (incl. the first)
    MaxModeChanges,   \* gtid_mode steps
    MaxRestarts,      \* source restarts
    MaxKills,         \* PBS kills
    MaxDrops,         \* connection drops while the source is up
    ExitOnDumpError,  \* TRUE = current code
    StartMode         \* initial gtid_mode: 0 OFF, 1 OFF_PERMISSIVE, 2 ON_PERMISSIVE, 3 ON

Range(s) == {s[i] : i \in DOMAIN s}
Max(S) == CHOOSE x \in S : \A y \in S : y <= x

VARIABLES
    \* source
    sFiles,     \* binlog files: [prev |-> GTIDs before it, trx |-> <<[id, g]>>]
    sFirst,     \* index of the oldest file not purged
    sMode, sUp, nextId, modeChanges, restarts,
    \* PBS
    stored,     \* flushed transactions (GTID numbers), in storage order
    adopted,    \* gtid_purged adopted by an empty storage
    buf,        \* received events not flushed: <<id, "b" | "e">>
    st,         \* "idle" | "selected" | "stream" | "exited"
    req,        \* the GTID set sent with COM_BINLOG_DUMP_GTID
    cf, ci, ch, \* dump cursor: file, transaction, 0 = next event is the first
    kills, drops,
    why         \* why PBS exited

vars == <<sFiles, sFirst, sMode, sUp, nextId, modeChanges, restarts,
          stored, adopted, buf, st, req, cf, ci, ch, kills, drops, why>>
srcVars == <<sFiles, sFirst, sMode, sUp, nextId, modeChanges, restarts>>
pbsVars == <<stored, adopted, buf, st, req, cf, ci, ch, kills, drops, why>>

\* every transaction the source ever wrote, in commit order
AllTrx == LET F[i \in 0..Len(sFiles)] ==
                IF i = 0 THEN <<>> ELSE F[i - 1] \o sFiles[i].trx
          IN F[Len(sFiles)]
GtidsIn(s) == {s[i].id : i \in {j \in DOMAIN s : s[j].g}}
SrcGtids == GtidsIn(AllTrx)
SrcPurged == sFiles[sFirst].prev      \* @@gtid_purged
PbsSet == adopted \cup Range(stored)  \* what PBS sends / has

Init ==
    /\ sFiles = <<[prev |-> {}, trx |-> <<>>]>>
    /\ sFirst = 1 /\ sMode = StartMode /\ sUp = TRUE /\ nextId = 1
    /\ modeChanges = 0 /\ restarts = 0
    /\ stored = <<>> /\ adopted = {} /\ buf = <<>> /\ st = "idle"
    /\ req = {} /\ cf = 0 /\ ci = 0 /\ ch = 0 /\ kills = 0 /\ drops = 0 /\ why = ""

-----------------------------------------------------------------------------
(* Source.                                                                 *)

Commit ==
    /\ sUp /\ nextId <= MaxTrx
    /\ LET last == Len(sFiles) IN
       sFiles' = [sFiles EXCEPT ![last].trx =
                    Append(@, [id |-> nextId, g |-> sMode >= 2])]
    /\ nextId' = nextId + 1
    /\ UNCHANGED <<sFirst, sMode, sUp, modeChanges, restarts>> /\ UNCHANGED pbsVars

NewFile == Append(sFiles, [prev |-> SrcGtids \cup SrcPurged, trx |-> <<>>])

FlushLogs ==
    /\ sUp /\ Len(sFiles) < MaxFiles
    /\ sFiles' = NewFile
    /\ UNCHANGED <<sFirst, sMode, sUp, nextId, modeChanges, restarts>>
    /\ UNCHANGED pbsVars

PurgeLogs ==
    /\ sUp
    /\ sFirst < Len(sFiles)
    /\ st = "stream" => sFirst < cf
    /\ sFirst' = sFirst + 1
    /\ UNCHANGED <<sFiles, sMode, sUp, nextId, modeChanges, restarts>>
    /\ UNCHANGED pbsVars

SetMode ==
    /\ sUp /\ modeChanges < MaxModeChanges
    /\ \E m \in {sMode - 1, sMode + 1} \cap 0..3 : sMode' = m
    /\ modeChanges' = modeChanges + 1
    /\ UNCHANGED <<sFiles, sFirst, sUp, nextId, restarts>> /\ UNCHANGED pbsVars

Shutdown ==
    /\ sUp /\ restarts < MaxRestarts /\ Len(sFiles) < MaxFiles
    /\ sUp' = FALSE
    /\ restarts' = restarts + 1
    /\ UNCHANGED <<sFiles, sFirst, sMode, nextId, modeChanges>> /\ UNCHANGED pbsVars

StartUp ==
    /\ ~sUp
    /\ sUp' = TRUE
    /\ sFiles' = NewFile
    /\ UNCHANGED <<sFirst, sMode, nextId, modeChanges, restarts>> /\ UNCHANGED pbsVars

-----------------------------------------------------------------------------
(* PBS.                                                                    *)

CompleteIds(b) == [i \in 1..Cardinality({j \in DOMAIN b : b[j][2] = "e"}) |->
                     LET ends == {j \in DOMAIN b : b[j][2] = "e"}
                         \* the i-th end event
                         nth == CHOOSE j \in ends :
                                  Cardinality({k \in ends : k <= j}) = i
                     IN b[nth][1]]
LastEnd(b) == IF \E j \in DOMAIN b : b[j][2] = "e"
              THEN Max({j \in DOMAIN b : b[j][2] = "e"}) ELSE 0

\* flush the complete transactions; the incomplete tail stays buffered
FlushedState ==
    /\ stored' = stored \o CompleteIds(buf)
    /\ buf' = SubSeq(buf, LastEnd(buf) + 1, Len(buf))

\* connect + SELECT @@GLOBAL.gtid_purged for an empty storage
Connect ==
    /\ st = "idle" /\ sUp
    /\ adopted' = IF stored = <<>> THEN SrcPurged ELSE adopted
    /\ st' = "selected"
    /\ UNCHANGED <<buf, stored, req, cf, ci, ch, kills, drops, why>> /\ UNCHANGED srcVars

\* the source refused or aborted the dump with an error packet
DumpError(reason) ==
    \* discard_incomplete_transaction_events() + flush (or ~storage())
    /\ stored' = stored \o CompleteIds(buf)
    /\ buf' = <<>>
    /\ st' = IF ExitOnDumpError THEN "exited" ELSE "idle"
    /\ why' = reason

\* COM_BINLOG_DUMP_GTID
Dump ==
    /\ st = "selected"
    /\ IF ~sUp
       THEN st' = "idle" /\ UNCHANGED <<stored, buf, why, req, cf, ci, ch>>
       ELSE IF sMode # 3
       THEN DumpError("auto-position requires gtid_mode = ON")
            /\ UNCHANGED <<req, cf, ci, ch>>
       ELSE IF ~(SrcPurged \subseteq PbsSet)
       THEN DumpError("the source purged GTIDs PBS does not have")
            /\ UNCHANGED <<req, cf, ci, ch>>
       ELSE /\ req' = PbsSet
            /\ cf' = Max({f \in sFirst..Len(sFiles) : sFiles[f].prev \subseteq PbsSet})
            /\ ci' = 1 /\ ch' = 0
            /\ st' = "stream"
            /\ UNCHANGED <<stored, buf, why>>
    /\ UNCHANGED <<adopted, kills, drops>> /\ UNCHANGED srcVars

\* the binlog sender produces the next event
Receive ==
    /\ st = "stream" /\ sUp
    /\ LET file == sFiles[cf] IN
       IF ci <= Len(file.trx)
       THEN LET t == file.trx[ci] IN
            IF t.g /\ t.id \in req
            THEN ci' = ci + 1 /\ UNCHANGED <<buf, stored, st, why, ch>>
            ELSE IF ~t.g
            THEN DumpError("anonymous transaction with auto-position")
                 /\ UNCHANGED <<ci, ch>>
            ELSE IF ch = 0
            THEN buf' = Append(buf, <<t.id, "b">>) /\ ch' = 1
                 /\ UNCHANGED <<ci, stored, st, why>>
            ELSE buf' = Append(buf, <<t.id, "e">>) /\ ch' = 0 /\ ci' = ci + 1
                 /\ UNCHANGED <<stored, st, why>>
       ELSE /\ cf < Len(sFiles)        \* ROTATE: on to the next file
            /\ UNCHANGED <<buf, stored, st, why, ch>>
            /\ ci' = 1
    /\ IF ci <= Len(sFiles[cf].trx) THEN UNCHANGED cf
       ELSE cf' = cf + 1
    /\ UNCHANGED <<adopted, req, kills, drops>> /\ UNCHANGED srcVars

\* size / interval checkpoint
Checkpoint ==
    /\ LastEnd(buf) > 0
    /\ FlushedState
    /\ UNCHANGED <<adopted, st, req, cf, ci, ch, kills, drops, why>> /\ UNCHANGED srcVars

\* CR_SERVER_LOST (source shut down, network) or read timeout
Disconnect ==
    /\ st = "stream"
    /\ sUp => drops < MaxDrops
    /\ drops' = IF sUp THEN drops + 1 ELSE drops
    /\ FlushedState
    /\ st' = "idle"
    /\ UNCHANGED <<adopted, req, cf, ci, ch, kills, why>> /\ UNCHANGED srcVars

Kill ==
    /\ st \notin {"exited"} /\ kills < MaxKills
    /\ kills' = kills + 1
    /\ buf' = <<>> /\ st' = "idle"
    /\ adopted' = IF stored = <<>> THEN {} ELSE adopted
    /\ UNCHANGED <<stored, req, cf, ci, ch, drops, why>> /\ UNCHANGED srcVars

PbsNext == Connect \/ Dump \/ Receive \/ Checkpoint \/ Disconnect
SrcNext == Commit \/ FlushLogs \/ PurgeLogs \/ SetMode \/ Shutdown \/ StartUp
Next == PbsNext \/ SrcNext \/ Kill

\* PBS keeps working; a dead connection is noticed; the source eventually
\* comes back up
Fairness ==
    /\ WF_vars(Connect) /\ WF_vars(Dump) /\ WF_vars(Receive)
    /\ WF_vars(Checkpoint) /\ WF_vars(st = "stream" /\ ~sUp /\ Disconnect)
    /\ WF_vars(StartUp)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties.                                                             *)

\* no transaction is stored twice
NoDuplicates == \A i, j \in DOMAIN stored : i # j => stored[i] # stored[j]

\* only GTID transactions of the source are stored
OnlySourceGtids == Range(stored) \subseteq SrcGtids

\* no GTID transaction committed before the last stored one is missing
NoHoles ==
    stored # <<>> =>
      LET all == AllTrx
          lastPos == CHOOSE p \in DOMAIN all : all[p].id = stored[Len(stored)]
      IN \A p \in 1..lastPos : all[p].g => all[p].id \in PbsSet

\* where the source would start a dump for PBS's current set
StartFile == Max({f \in sFirst..Len(sFiles) : sFiles[f].prev \subseteq PbsSet})

\* an anonymous transaction lies on the dump's path and a GTID transaction
\* PBS lacks was committed after it: every auto-position client fails at
\* the anonymous one with ER 1236, and no later source change helps (newer
\* files' Previous_gtids include the missing GTID, so the dump keeps
\* starting before the anonymous transaction; purging that file puts the
\* missing GTID into gtid_purged). Without a missing GTID after it, a
\* rotation unblocks the dump.
Blocked ==
    LET all == AllTrx
        \* positions in AllTrx of the files from StartFile on
        before(f) == LET F[i \in 0..Len(sFiles)] ==
                           IF i = 0 THEN 0 ELSE F[i - 1] + Len(sFiles[i].trx)
                     IN F[f - 1]
        from == before(StartFile) + 1
    IN /\ SrcPurged \subseteq PbsSet
       /\ \E p \in from..Len(all) :
            /\ ~all[p].g
            /\ \E q \in (p + 1)..Len(all) : all[q].g /\ all[q].id \notin PbsSet

\* the source can never serve PBS again (an empty storage re-reads
\* @@gtid_purged on every connect, so a missing purged GTID is permanent
\* only once something is stored)
Hopeless == (~(SrcPurged \subseteq PbsSet) /\ stored # <<>>) \/ Blocked

\* PBS exits only when no auto-position client could ever continue
ExitOnlyWhenHopeless == st = "exited" => Hopeless

\* the same, apart from a source at gtid_mode OFF when PBS (re)connects
ExitOnlyWhenHopelessOrOff ==
    st = "exited" => Hopeless \/ why = "auto-position requires gtid_mode = ON"

\* the same, apart from classes 1 and 3 (shows whether class 2 is reachable)
ExitOnlyWhenHopelessOrOneOrThree ==
    st = "exited" => Hopeless \/ why = "auto-position requires gtid_mode = ON"
                              \/ (why = "the source purged GTIDs PBS does not have"
                                  /\ stored = <<>>)

\* the same, apart from the three known classes
ExitOnlyWhenHopelessOrKnown ==
    st = "exited" => Hopeless \/ why \in
      {"auto-position requires gtid_mode = ON",
       "anonymous transaction with auto-position"}
                              \/ (why = "the source purged GTIDs PBS does not have"
                                  /\ stored = <<>>)

\* once the source stops changing, PBS ends up with every GTID transaction
\* (or has a permanent reason not to, or the source stays below gtid_mode
\* ON, which no auto-position replica can follow)
CatchesUp ==
    <>[](st = "exited" \/ Hopeless \/ sMode # 3
         \/ SrcGtids \subseteq PbsSet)

=============================================================================
