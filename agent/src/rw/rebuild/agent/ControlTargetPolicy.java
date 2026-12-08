package rw.rebuild.agent;

/**
 * Guards the control identity to the player represented by the running game instance.
 * A network host is still a local player; the server role alone must not reject it.
 */
final class ControlTargetPolicy {
    private ControlTargetPolicy() {
    }

    static String failureReason(
        Object gameLocalPlayer,
        int gameLocalPlayerId,
        boolean networkGame,
        Object networkLocalPlayer
    ) {
        if (gameLocalPlayer == null) {
            return "local_player_missing";
        }
        if (gameLocalPlayerId < 0) {
            return "server_player_not_controllable";
        }
        if (networkGame && networkLocalPlayer == null) {
            return "network_local_player_missing";
        }
        if (networkGame && networkLocalPlayer != gameLocalPlayer) {
            return "network_local_player_mismatch";
        }
        return null;
    }
}
