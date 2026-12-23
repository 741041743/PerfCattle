// Main-thread dispatcher for PerfCattleCapture.
//
// Unity APIs used by the capture helper (Memory Profiler snapshots and
// pause/resume/step in particular) have to run on the main thread.
// PerfCattleCapture creates this component automatically; do not add it to a
// scene yourself.
using System;
using System.Collections.Concurrent;
using UnityEngine;

public sealed class PerfCattleCaptureRunner : MonoBehaviour
{
    static readonly ConcurrentQueue<Action> queue = new ConcurrentQueue<Action>();

    internal static void Enqueue(Action action)
    {
        if (action != null) queue.Enqueue(action);
    }

    internal static void Tick()
    {
        Action action;
        while (queue.TryDequeue(out action))
        {
            try { action(); }
            catch (Exception e) { Debug.LogException(e); }
        }
        PerfCattleGameStats.Tick();
    }

    void Update()
    {
        // Once the helper installs its end-of-frame PlayerLoop tick (on the
        // first pause), Tick() runs from there so pause/resume/step commands
        // keep working even when gameplay Update systems are filtered out.
        if (!PerfCattleCapture.PlayerLoopTickInstalled)
        {
            Tick();
        }
    }

    void OnApplicationQuit()
    {
        PerfCattleCapture.RestorePlayerLoopOnQuit();
        PerfCattleCapture.DisableProfiler();
    }
}
