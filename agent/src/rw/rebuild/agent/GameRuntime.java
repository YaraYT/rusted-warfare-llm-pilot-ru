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
    private long lastHealthSentAt = Long.MIN_VALUE;
    private String lastCallbackErrorStage;
    private String lastCallbackError;
    private long lastCallbackErrorAt;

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
        boolean matchReady = false;
        try {
            matchReady = synchronizeMatch(engine);
            recordCallbackSuccess("synchronize_match");
        } catch (Throwable failure) {
            recordCallbackFailure("synchronize_match", failure);
            // A failed identity/match synchronization must fail closed. Do not execute
            // queued commands against a possibly stale or partially switched player.
            controlBlocked = true;
            controlReason = "game_tick_sync_error";
            matchReady = false;
            try {
                commands.reset(engine, "game_tick_sync_error");
                publishControlContext(engine, "blocked", "game_tick_sync_error");
            } catch (Throwable secondary) {
                recordCallbackFailure("block_after_sync_error", secondary);
            }
        }

        // Telemetry and command execution are deliberately isolated. A map/snapshot
        // serialization error must not skip the inbound command queue for this tick.
        try {
            if (server.hasClient() && controlContextConnectionVersion != server.connectionVersion()) {
                publishCurrentControlContext(engine);
            }
            recordCallbackSuccess("publish_control_context");
        } catch (Throwable failure) {
            recordCallbackFailure("publish_control_context", failure);
        }

        if (matchReady) {
            try {
                commands.observe(engine);
                recordCallbackSuccess("observe_pending_commands");
            } catch (Throwable failure) {
                recordCallbackFailure("observe_pending_commands", failure);
            }
            try {
                emitState(engine);
                recordCallbackSuccess("emit_state");
            } catch (Throwable failure) {
                recordCallbackFailure("emit_state", failure);
            }
        }

        // Always drain inbound requests, even if observation or map rendering failed.
        // GameCommands revalidates the match, player, unit ownership and command policy.
        try {
            drainCommands(engine);
            recordCallbackSuccess("drain_commands");
        } catch (Throwable failure) {
            recordCallbackFailure("drain_commands", failure);
        }

        try {
            publishHealth(engine);
            recordCallbackSuccess("publish_health");
        } catch (Throwable failure) {
            recordCallbackFailure("publish_health", failure);
        }
        lastTick = engine.bx;
        lastGameMs = engine.by;
    }

    private void recordCallbackSuccess(String stage) {
        if (stage.equals(lastCallbackErrorStage)) {
            lastCallbackErrorStage = null;
            lastCallbackError = null;
            lastCallbackErrorAt = 0L;
        }
    }

    private void recordCallbackFailure(String stage, Throwable failure) {
        lastCallbackErrorStage = stage;
        String message = failure == null ? "unknown" : failure.getClass().getSimpleName()
            + (failure.getMessage() == null ? "" : ": " + failure.getMessage());
        lastCallbackError = message.length() > 200 ? message.substring(0, 200) : message;
        lastCallbackErrorAt = System.currentTimeMillis();
        Log.error("game-thread callback failed at " + stage, failure);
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
            lastCallbackErrorStage = null;
            lastCallbackError = null;
            lastCallbackErrorAt = 0L;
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

        String failure = localPlayerFailure(engine, localPlayer);
        if (failure != null) {
            blockControl(engine, failure);
            return false;
        }
        // A temporary engine/network identity gap must not disable the agent for
        // the rest of the match. Resume only after the originally bound object is
        // back in engine.bs and still matches the network-local player. Never rebind
        // to a different team in the middle of a match.
        if (controlBlocked) {
            controlBlocked = false;
            controlReason = null;
            publishControlContext(engine, "active", null);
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

    private static String limitedText(String value, int limit) {
        if (value == null || value.length() <= limit) {
            return value;
        }
        return value.substring(0, limit);
    }

    private static Integer teamId(Object player) {
        return player instanceof n ? Integer.valueOf(((n) player).k) : null;
    }

    private Integer networkLocalPlayerId(l engine) {
        if (engine.bX == null || !engine.bX.B) {
            return null;
        }
        return teamId(engine.bX.z);
    }

    private boolean identityMatches(l engine) {
        return engine.bX == null || !engine.bX.B || engine.bs == engine.bX.z;
    }

    private void publishHealth(l engine) {
        if (!server.hasClient()) {
            return;
        }
        long now = System.nanoTime();
        if (lastHealthSentAt != Long.MIN_VALUE && now - lastHealthSentAt < 2_000_000_000L) {
            return;
        }
        lastHealthSentAt = now;
        Map<String, Object> event = new LinkedHashMap<String, Object>();
        event.put("type", "health");
        event.put("match_id", matchId);
        event.put("tick", Integer.valueOf(engine.bx));
        event.put("game_ms", Integer.valueOf(engine.by));
        event.put("control_status", controlBlocked ? "blocked"
            : (localPlayer != null && controlTeam(engine) != null ? "active" : "waiting"));
        event.put("control_reason", limitedText(controlReason, 160));
        event.put("game_local_player_id", teamId(engine.bs));
        event.put("bound_player_id", teamId(localPlayer));
        event.put("network_local_player_id", networkLocalPlayerId(engine));
        event.put("identity_matches", Boolean.valueOf(identityMatches(engine)));
        event.put("pending_commands", Integer.valueOf(commands.pendingCount()));
        event.put("delegated_units", Integer.valueOf(commands.delegatedIds().size()));
        event.put("last_callback_error_stage", limitedText(lastCallbackErrorStage, 80));
        event.put("last_callback_error", lastCallbackError);
        event.put("last_callback_error_at", Long.valueOf(lastCallbackErrorAt));
        server.send(Json.write(event));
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
        event.put("game_local_player_id", teamId(engine.bs));
        event.put("bound_player_id", teamId(localPlayer));
        event.put("network_local_player_id", networkLocalPlayerId(engine));
        event.put("identity_matches", Boolean.valueOf(identityMatches(engine)));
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
                mapDirty = false;
                lastSnapshotSecond = Long.MIN_VALUE;
                recordCallbackSuccess("map_observation");
            } catch (Throwable failure) {
                Map<String, Object> error = new LinkedHashMap<String, Object>();
                error.put("type", "map");
                error.put("complete", Boolean.FALSE);
                error.put("match_id", matchId);
                error.put("seq", Long.valueOf(currentSeq));
                error.put("error", "map_observation_failed");
                server.send(Json.write(error));
                // Keep mapDirty=true so a transient reflection/serialization failure
                // is retried rather than leaving the dashboard without a map forever.
                recordCallbackFailure("map_observation", failure);
            }
        }
        long gameS = gameSeconds(engine);
        if (server.hasClient() && (connectionChanged || gameS != lastSnapshotSecond)) {
            currentSeq++;
            try {
                server.send(StateSnapshots.snapshot(engine, matchId, currentSeq, localPlayer,
                    commands.delegatedIds()));
                lastSnapshotSecond = gameS;
                recordCallbackSuccess("snapshot_observation");
            } catch (Throwable failure) {
                recordCallbackFailure("snapshot_observation", failure);
            }
        }
        seenConnectionVersion = connection;
    }

    private void drainCommands(l engine) {
        for (int i = 0; i < 128; i++) {
            NdjsonServer.InboundLine line = server.poll();
            if (line == null) {
                return;
            }
            try {
                commands.handle(engine, line);
            } catch (Throwable failure) {
                // One malformed/exceptional request must not poison the remaining
                // inbound queue for this game tick.
                recordCallbackFailure("handle_command", failure);
                try {
                    malformed(engine, "command_dispatch_exception", line.matchId);
                } catch (Throwable receiptFailure) {
                    recordCallbackFailure("command_error_receipt", receiptFailure);
                }
            }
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
        Map<String, Object> control = new LinkedHashMap<String, Object>();
        control.put("game_local_player_id", teamId(engine.bs));
        control.put("bound_player_id", teamId(localPlayer));
        control.put("network_local_player_id", networkLocalPlayerId(engine));
        control.put("active_control_team_id", teamId(controlTeam(engine)));
        control.put("identity_matches", Boolean.valueOf(identityMatches(engine)));
        control.put("control_blocked", Boolean.valueOf(controlBlocked));
        control.put("control_reason", limitedText(controlReason, 160));
        control.put("tick", Integer.valueOf(engine.bx));
        control.put("game_ms", Integer.valueOf(engine.by));
        line.put("control", control);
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
