package rw.rebuild.agent;

import com.corrodinggames.rts.game.n;
import com.corrodinggames.rts.gameFramework.l;
import java.util.LinkedHashMap;
import java.util.Map;

final class GameRuntime implements MatchProvider {
    private final boolean allowMultiplayer;
    private NdjsonServer server;
    private GameCommands commands;
    private volatile GameTickObject tickObject;
    private java.lang.reflect.Field logicQueueField;
    private volatile String matchId;
    private Object activeMap;
    private n localPlayer;
    private boolean controlBlocked;
    private String controlReason;
    private long matchCounter;
    private long currentSeq;
    private int lastTick = -1;
    private int lastGameMs = -1;
    private long lastSnapshotSecond = Long.MIN_VALUE;
    private long seenConnectionVersion = -1;
    private long controlContextConnectionVersion = -1;
    private boolean mapDirty = true;

    GameRuntime() {
        this(false);
    }

    GameRuntime(boolean allowMultiplayer) {
        this.allowMultiplayer = allowMultiplayer;
    }

    void attach(NdjsonServer server) {
        this.server = server;
        this.commands = new GameCommands(this);
    }

    @Override
    public String currentMatchId() {
        return matchId;
    }

    @Override
    public boolean multiplayerAllowed() {
        return allowMultiplayer;
    }

    long currentSeq() {
        return currentSeq;
    }

    NdjsonServer server() {
        return server;
    }

    void start() {
        Thread thread = new Thread(new Runnable() {
            @Override
            public void run() {
                bootstrapLoop();
            }
        }, "rw-rebuild-bootstrap");
        thread.setDaemon(true);
        thread.start();
    }

    private void bootstrapLoop() {
        while (true) {
            try {
                ensureTickScheduled();
            } catch (Throwable failure) {
                Log.error("bootstrap failed", failure);
            }
            try {
                Thread.sleep(250);
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
                return;
            }
        }
    }

    private void ensureTickScheduled() throws Exception {
        if (server == null) {
            return;
        }
        l engine = l.B();
        if (engine == null) {
            return;
        }
        java.util.concurrent.ConcurrentLinkedQueue<Runnable> queue = logicQueue(engine);
        synchronized (this) {
            if (tickObject != null && tickObject.attachedAndCurrent(engine, queue)) {
                return;
            }
            if (tickObject != null) {
                tickObject.stop();
            }
            tickObject = new GameTickObject(this, engine, queue);
            queue.offer(tickObject);
            Log.info("game-thread callback scheduled");
        }
    }

    @SuppressWarnings("unchecked")
    private java.util.concurrent.ConcurrentLinkedQueue<Runnable> logicQueue(l engine) throws Exception {
        if (logicQueueField == null) {
            logicQueueField = Class.forName("com.corrodinggames.rts.game.i").getDeclaredField("k");
            logicQueueField.setAccessible(true);
        }
        Object queue = logicQueueField.get(engine);
        if (!(queue instanceof java.util.concurrent.ConcurrentLinkedQueue)) {
            throw new IllegalStateException("game logic queue has an unexpected type");
        }
        return (java.util.concurrent.ConcurrentLinkedQueue<Runnable>) queue;
    }

    void tickCallbackStopped(GameTickObject callback) {
        if (tickObject == callback) {
            tickObject = null;
        }
    }

    void onGameTick() {
        l engine = l.B();
        if (engine == null) {
            return;
        }
        try {
            boolean matchReady = synchronizeMatch(engine);
            // A client may connect after the match has already started. Re-send the
            // authoritative local-player binding for each new NDJSON connection.
            if (server.hasClient() && controlContextConnectionVersion != server.connectionVersion()) {
                publishCurrentControlContext(engine);
            }
            if (matchReady) {
                commands.observe(engine);
                emitState(engine);
            }
            // Always drain inbound requests. If the local-player identity is not valid,
            // GameCommands rejects them instead of allowing an old queue to execute later.
            drainCommands(engine);
            lastTick = engine.bx;
            lastGameMs = engine.by;
        } catch (Throwable failure) {
            Log.error("game tick failed", failure);
        }
    }

    private boolean synchronizeMatch(l engine) {
        if (engine.bL == null) {
            if (activeMap != null) {
                commands.reset(engine, "match_ended");
                activeMap = null;
                localPlayer = null;
                controlBlocked = false;
                controlReason = null;
                matchId = null;
                currentSeq = 0;
                lastTick = -1;
                lastGameMs = -1;
                mapDirty = true;
                publishControlContext(engine, "waiting", "match_ended");
            }
            return false;
        }

        boolean newMatch = activeMap == null || activeMap != engine.bL
            || engine.bx < lastTick || engine.by < lastGameMs;
        if (newMatch) {
            if (activeMap != null) {
                commands.reset(engine, "match_changed");
            }
            activeMap = engine.bL;
            localPlayer = null;
            controlBlocked = false;
            controlReason = null;
            matchCounter++;
            matchId = "match-" + matchCounter;
            currentSeq = 1;
            lastSnapshotSecond = Long.MIN_VALUE;
            mapDirty = true;
            Map<String, Object> event = new LinkedHashMap<String, Object>();
            event.put("type", "match");
            event.put("match_id", matchId);
            event.put("seq", Long.valueOf(currentSeq));
            event.put("game_s", Long.valueOf(gameSeconds(engine)));
            event.put("game_ms", Integer.valueOf(engine.by));
            event.put("tick", Integer.valueOf(engine.bx));
            event.put("cleared", new String[]{"request_ids", "pending_commands", "delegation"});
            server.send(Json.write(event));
        }

        if (localPlayer == null) {
            String failure = localPlayerFailure(engine, engine.bs);
            if (failure != null) {
                blockControl(engine, failure);
                return false;
            }
            localPlayer = engine.bs;
            controlBlocked = false;
            controlReason = null;
            publishControlContext(engine, "active", null);
            return true;
        }

        if (engine.bs != localPlayer) {
            blockControl(engine, "local_player_changed");
            return false;
        }

        // Once a bound player becomes invalid or changes, do not silently resume
        // later in the same match. A fresh match is required to establish a new binding.
        if (controlBlocked) {
            return false;
        }
        String failure = localPlayerFailure(engine, localPlayer);
        if (failure != null) {
            blockControl(engine, failure);
            return false;
        }
        return true;
    }

    private String localPlayerFailure(l engine, n candidate) {
        boolean networkGame = engine.bX != null && engine.bX.B;
        Object networkLocalPlayer = networkGame ? engine.bX.z : null;
        int playerId = candidate == null ? -1 : candidate.k;
        return ControlTargetPolicy.failureReason(candidate, playerId, networkGame, networkLocalPlayer);
    }

    n controlTeam(l engine) {
        if (localPlayer == null || controlBlocked || engine.bs != localPlayer) {
            return null;
        }
        return localPlayerFailure(engine, localPlayer) == null ? localPlayer : null;
    }

    String controlReason() {
        return controlReason;
    }

    private void blockControl(l engine, String reason) {
        if (!controlBlocked || !reason.equals(controlReason)) {
            commands.reset(engine, reason);
            controlBlocked = true;
            controlReason = reason;
            publishControlContext(engine, "blocked", reason);
        }
    }

    private void publishCurrentControlContext(l engine) {
        if (activeMap == null || matchId == null) {
            publishControlContext(engine, "waiting", "match_not_started");
        } else if (controlBlocked) {
            publishControlContext(engine, "blocked", controlReason);
        } else if (localPlayer != null && controlTeam(engine) != null) {
            publishControlContext(engine, "active", null);
        } else {
            String reason = localPlayerFailure(engine, engine.bs);
            publishControlContext(engine, "waiting", reason == null ? "awaiting_local_player" : reason);
        }
    }

    private void publishControlContext(l engine, String status, String reason) {
        controlContextConnectionVersion = server.connectionVersion();
        Map<String, Object> event = new LinkedHashMap<String, Object>();
        event.put("type", "control_context");
        event.put("status", status);
        event.put("source", "local_player");
        event.put("role", localPlayerRole(engine));
        event.put("match_id", matchId);
        event.put("team_id", localPlayer == null ? null : Integer.valueOf(localPlayer.k));
        if (reason != null) {
            event.put("reason", reason);
        }
        event.put("message", controlMessage(status, reason, localPlayerRole(engine)));
        server.send(Json.write(event));
    }

    private String localPlayerRole(l engine) {
        if (engine.bX == null || !engine.bX.B || engine.bX.F) {
            return "singleplayer";
        }
        // The local player exists on both the host and a connected client.
        // Do not infer the controlled side from server/client authority flags.
        return "local_player";
    }

    private String controlMessage(String status, String reason, String role) {
        if ("active".equals(status)) {
            if ("host".equals(role)) {
                return "ИИ закреплён за локальным игроком-хостом и управляет только его юнитами.";
            }
            if ("client".equals(role)) {
                return "ИИ закреплён за локальным игроком-клиентом и управляет только его юнитами.";
            }
            return "ИИ закреплён за локальным игроком этого экземпляра игры.";
        }
        if ("match_ended".equals(reason) || "match_not_started".equals(reason)) {
            return "Матч не активен; управление ожидает запуска игры.";
        }
        if ("awaiting_local_player".equals(reason) || "local_player_missing".equals(reason)) {
            return "Ожидается назначение локального игрока движком. До подтверждения снимки и приказы не передаются.";
        }
        if ("server_player_not_controllable".equals(reason)) {
            return "Вместо игрового игрока обнаружена служебная серверная/административная запись. Снимки юнитов и приказы заблокированы.";
        }
        if ("network_local_player_missing".equals(reason)) {
            return "Сетевой матч активен, но локальный игрок ещё не подтверждён сетевым движком. Приказы заблокированы.";
        }
        if ("network_local_player_mismatch".equals(reason)) {
            return "Локальный игрок игрового движка не совпадает с локальным игроком сетевого движка. Управление остановлено для защиты от чужой армии.";
        }
        if ("local_player_changed".equals(reason)) {
            return "Локальный игрок изменился в середине матча. Агент не переназначается на другую сторону; управление остановлено до восстановления исходного игрока или нового матча.";
        }
        return "Локальный игрок не подтверждён. Снимки юнитов и приказы заблокированы до подтверждения.";
    }

    private void emitState(l engine) {
        long connection = server.connectionVersion();
        boolean connectionChanged = connection != seenConnectionVersion;
        if (server.hasClient() && (mapDirty || connectionChanged)) {
            currentSeq++;
            try {
                server.send(StateSnapshots.map(engine, matchId, currentSeq));
            } catch (Throwable failure) {
                Map<String, Object> error = new LinkedHashMap<String, Object>();
                error.put("type", "map");
                error.put("complete", Boolean.FALSE);
                error.put("match_id", matchId);
                error.put("seq", Long.valueOf(currentSeq));
                error.put("error", "map_observation_failed");
                server.send(Json.write(error));
                Log.error("map observation failed", failure);
            }
            mapDirty = false;
            lastSnapshotSecond = Long.MIN_VALUE;
        }
        long gameS = gameSeconds(engine);
        if (server.hasClient() && (connectionChanged || gameS != lastSnapshotSecond)) {
            currentSeq++;
            server.send(StateSnapshots.snapshot(engine, matchId, currentSeq, localPlayer,
                commands.delegatedIds()));
            lastSnapshotSecond = gameS;
        }
        seenConnectionVersion = connection;
    }

    private void drainCommands(l engine) {
        for (int i = 0; i < 128; i++) {
            NdjsonServer.InboundLine line = server.poll();
            if (line == null) {
                return;
            }
            commands.handle(engine, line);
        }
    }

    void malformed(l engine, String error, String matchAtRead) {
        receipt(null, engine, "failed", 0, error, null, matchAtRead);
    }

    void receipt(CommandRequest request, l engine, String stage, int acceptedCount,
        String error, Map<String, Object> detail) {
        receipt(request, engine, stage, acceptedCount, error, detail, matchId);
    }

    void receipt(CommandRequest request, l engine, String stage, int acceptedCount,
        String error, Map<String, Object> detail, String receiptMatch) {
        Map<String, Object> line = new LinkedHashMap<String, Object>();
        line.put("type", "receipt");
        line.put("request_id", request == null ? null : request.requestId);
        line.put("task_id", request == null ? null : request.taskId);
        line.put("actor", request == null ? null : request.actor);
        line.put("verb", request == null ? null : request.verb);
        line.put("match_id", receiptMatch);
        line.put("stage", stage);
        line.put("game_s", Long.valueOf(gameSeconds(engine)));
        line.put("game_ms", Integer.valueOf(engine.by));
        line.put("tick", Integer.valueOf(engine.bx));
        line.put("base_seq", request == null ? null : Long.valueOf(request.baseSeq));
        line.put("valid_until", request == null ? null : Long.valueOf(request.validUntil));
        line.put("accepted_count", Integer.valueOf(acceptedCount));
        if (error != null) {
            line.put("error", error);
        }
        if (detail != null) {
            line.put("detail", detail);
        }
        server.send(Json.write(line));
    }

    static long gameSeconds(l engine) {
        return Math.max(0, engine.by) / 1000L;
    }
}
