package com.jiurongzhaozs.dsq;

/** Shared, process-local state between the foreground service and the activity. */
public final class RuntimeState {
    public enum Phase {
        IDLE,
        INSTALLING,
        STARTING,
        READY,
        ERROR,
        STOPPED
    }

    public static volatile Phase phase = Phase.IDLE;
    public static volatile String detail = "";
    public static volatile String url = null;
    public static volatile String logTail = "";

    private RuntimeState() {
    }

    static void set(Phase newPhase, String newDetail, String newUrl, String newLogTail) {
        phase = newPhase;
        detail = newDetail == null ? "" : newDetail;
        url = newUrl;
        logTail = newLogTail == null ? "" : newLogTail;
    }
}
