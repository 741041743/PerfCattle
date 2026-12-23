// PerfCattle Unity capture helper.
//
// Drop this file (and PerfCattleCaptureRunner.cs) anywhere in a Unity project.
// No scene wiring is needed: RuntimeInitializeOnLoadMethod starts it in the
// player.  It does two things:
//
//   1. writes the Unity Profiler binary log to persistentDataPath/perfcattle/*.raw
//      (logging is off until PerfCattle sends "start")
//   2. accepts commands from PerfCattle on 127.0.0.1 (port written to port.txt)
//
// Commands (one line each):
//   ping                 -> ok <unity_version> <product_name> <debug_build>
//   start <name>         -> ok <path>       rotate the binary log to <name>.raw
//   snapshot <name> [flags] -> started <path> then ok <path> / err <reason>
//                          new-format .snap; flags defaults to 31
//                          (ManagedObjects|NativeObjects|NativeAllocations|
//                           NativeAllocationSites|NativeStackTraces)
//   stats                -> ok <json>       live Unity counters (frame time, draw calls, ...)
//   pause                -> ok paused       freeze gameplay/animation updates (rendering stays on)
//   resume               -> ok resumed      restore the original player loop
//   step [count]         -> ok <count>      while paused, run <count> rendered frames then pause again
//   stop                 -> ok              flush and close the log
//
// Requirements: a Development Build (the Profiler API is inert otherwise) and,
// for snapshots, the Memory Profiler package in the project. pause/resume/step
// require Unity 2019.3+ and PlayerLoop APIs.
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Text;
using System.Threading;
using UnityEngine;
using UnityEngine.Profiling;
#if UNITY_2019_3_OR_NEWER
using UnityEngine.LowLevel;
using Unity.Profiling;
#endif
#if UNITY_2022_2_OR_NEWER
using Unity.Profiling.Memory;
#endif

// Marker type used to keep PerfCattle's helper tick inside a filtered
// (paused) PlayerLoop.
public struct PerfCattlePlayerLoopTick { }

public static class PerfCattleCapture
{
    const int BasePort = 39777;
    const int PortTries = 24;
    // CaptureFlags: ManagedObjects|NativeObjects|NativeAllocations|
    // NativeAllocationSites|NativeStackTraces. NativeAllocations is what makes
    // Memory Labels and native allocation callstacks available in Memory
    // Profiler; use 12 (NativeAllocations|NativeAllocationSites) for a smaller
    // snapshot without native stack traces.
    const int SnapshotDefaultFlags = 31;

    static TcpListener listener;

    static int snapshotBusy;
    static Thread acceptThread;
    static string captureDir;
    static volatile bool running;

    // Pause/step state manipulated on the main thread (command handlers
    // enqueue work and wait for the completion event).
    static readonly object pauseLock = new object();
    static bool loopTickInstalled;
    static bool gamePaused;
    static int stepFramesRemaining;
    static bool stepJustStarted;
    static ManualResetEventSlim stepWaiter;
    static string stepWaiterResult;

#if UNITY_2019_3_OR_NEWER
    static PlayerLoopSystem baseLoop;
    static PlayerLoopSystem pausedLoop;
    static readonly HashSet<string> PausedBlockedPhases = new HashSet<string>
    {
        "UnityEngine.PlayerLoop.Update",
        "UnityEngine.PlayerLoop.FixedUpdate",
    };
    static readonly HashSet<string> PausedBlockedSystems = new HashSet<string>
    {
        "ScriptRunDelayedStartupFrame",
        "ScriptRunBehaviourLateUpdate",
        "DirectorUpdateAnimationBegin",
        "LegacyAnimationUpdate",
        "DirectorUpdateAnimationEnd",
        "DirectorDeferredEvaluate",
        "ParticleSystemBeginUpdateAll",
        "ConstraintManagerUpdate",
        "AIUpdatePostScript",
        "UIElementsUpdatePanels",
        "PhysicsLateUpdate",
        "Physics2DLateUpdate",
        "DirectorLateUpdate",
        "ScriptRunDelayedDynamicFrameRate",
        "VFXUpdate",
        "ParticleSystemEndUpdateAll",
        "DirectorRenderImage",
        "TriggerEndOfFrameCallbacks",
        "UpdateVideo",
        "UpdateVideoTextures",
    };
#endif

    internal static bool PlayerLoopTickInstalled
    {
        get { return loopTickInstalled; }
    }

    [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.BeforeSceneLoad)]
    static void Bootstrap()
    {
        if (Application.isEditor) return;
        try { StartCapture(); }
        catch (Exception e) { Debug.LogWarning("[PerfCattle] capture init failed: " + e); }
    }

    static void StartCapture()
    {
        captureDir = Path.Combine(Application.persistentDataPath, "perfcattle");
        Directory.CreateDirectory(captureDir);

        var runner = new GameObject("PerfCattleCaptureRunner");
        runner.hideFlags = HideFlags.HideAndDontSave;
        UnityEngine.Object.DontDestroyOnLoad(runner);
        runner.AddComponent<PerfCattleCaptureRunner>();

        int port = StartListener();
        File.WriteAllText(Path.Combine(captureDir, "port.txt"), port.ToString());
        WriteInfo();
        running = true;
        acceptThread = new Thread(AcceptLoop) { IsBackground = true, Name = "PerfCattleCapture" };
        acceptThread.Start();
        Debug.Log("[PerfCattle] capture helper ready on 127.0.0.1:" + port);
    }

    static int StartListener()
    {
        for (int i = 0; i < PortTries; i++)
        {
            int port = BasePort + i;
            try
            {
                var candidate = new TcpListener(IPAddress.Loopback, port);
                candidate.Start();
                listener = candidate;
                return port;
            }
            catch (SocketException) { }
        }
        throw new Exception("no free port in " + BasePort + "-" + (BasePort + PortTries - 1));
    }

    static void AcceptLoop()
    {
        while (running)
        {
            TcpClient client;
            try { client = listener.AcceptTcpClient(); }
            catch (Exception) { break; }
            // One command thread per client: a MemoryProfiler snapshot can take
            // minutes and must not block stats/ping/stop on other connections.
            TcpClient captured = client;
            var worker = new Thread(() =>
            {
                try { Handle(captured); }
                catch (Exception e) { Debug.LogWarning("[PerfCattle] command failed: " + e.Message); }
                finally { try { captured.Close(); } catch (Exception) { } }
            });
            worker.IsBackground = true;
            worker.Name = "PerfCattleCommand";
            try { worker.Start(); }
            catch (Exception e)
            {
                Debug.LogWarning("[PerfCattle] cannot start command thread: " + e.Message);
                try { captured.Close(); } catch (Exception) { }
            }
        }
    }

    static void Handle(TcpClient client)
    {
        using (var stream = client.GetStream())
        using (var reader = new StreamReader(stream, Encoding.UTF8))
        using (var writer = new StreamWriter(stream, new UTF8Encoding(false)) { AutoFlush = true })
        {
            string line;
            while ((line = reader.ReadLine()) != null)
            {
                line = line.Trim();
                if (line.Length == 0) continue;
                string[] parts = line.Split(new[] { ' ' }, 2);
                try
                {
                    switch (parts[0])
                    {
                        case "ping":
                            writer.WriteLine("ok " + Application.unityVersion + " "
                                             + Token(Application.productName) + " "
                                             + (Debug.isDebugBuild ? 1 : 0));
                            break;
                        case "start":
                            writer.WriteLine("ok " + RotateLogOnMainThread(Argument(parts, "profiler")));
                            break;
                        case "snapshot":
                        {
                            string snapshotArg = Argument(parts, DateTime.Now.ToString("yyyyMMdd_HHmmss"));
                            string snapshotName;
                            int snapshotFlags;
                            if (!ParseSnapshotArgs(snapshotArg, out snapshotName, out snapshotFlags))
                            {
                                writer.WriteLine("err invalid_snapshot_flags");
                                break;
                            }
                            if (Interlocked.CompareExchange(ref snapshotBusy, 1, 0) != 0)
                            {
                                writer.WriteLine("err snapshot_in_progress");
                                break;
                            }
                            try
                            {
                                TakeSnapshot(snapshotName, snapshotFlags, writer);
                            }
                            finally
                            {
                                Interlocked.Exchange(ref snapshotBusy, 0);
                            }
                            break;
                        }
                        case "stats":
                            writer.WriteLine("ok " + PerfCattleGameStats.Snapshot);
                            break;
                        case "pause":
                            writer.WriteLine(ExecuteMainThread(PauseInternal, 3000));
                            break;
                        case "resume":
                            writer.WriteLine(ExecuteMainThread(ResumeInternal, 3000));
                            break;
                        case "step":
                            writer.WriteLine(StepCommand(Argument(parts, "1")));
                            break;
                        case "stop":
                            // keep listening: another PerfCattle session can start later
                            DisableProfilerOnMainThread();
                            writer.WriteLine("ok");
                            break;
                        default:
                            writer.WriteLine("err unknown_command");
                            break;
                    }
                }
                catch (Exception e)
                {
                    writer.WriteLine("err " + Token(e.GetType().Name));
                }
            }
        }
    }

    static string ExecuteMainThread(Func<string> action, int timeoutMs)
    {
        string result = null;
        var done = new ManualResetEventSlim(false);
        PerfCattleCaptureRunner.Enqueue(() =>
        {
            try { result = action(); }
            catch (Exception e) { result = "err " + Token(e.GetType().Name); }
            finally { done.Set(); }
        });
        if (!done.Wait(timeoutMs))
        {
            return "err pause_timeout";
        }
        return result;
    }

    static string PauseInternal()
    {
#if UNITY_2019_3_OR_NEWER
        if (!EnsurePlayerLoopInstalled()) return "err pause_unsupported";
        lock (pauseLock)
        {
            gamePaused = true;
            CancelStepLocked("err step_cancelled");
            stepFramesRemaining = 0;
            stepJustStarted = false;
            PlayerLoop.SetPlayerLoop(pausedLoop);
        }
        return "ok paused";
#else
        return "err pause_unsupported";
#endif
    }

    static string ResumeInternal()
    {
#if UNITY_2019_3_OR_NEWER
        if (!loopTickInstalled)
        {
            gamePaused = false;
            return "ok resumed";
        }
        lock (pauseLock)
        {
            gamePaused = false;
            CancelStepLocked("err step_cancelled");
            PlayerLoop.SetPlayerLoop(baseLoop);
        }
        return "ok resumed";
#else
        return "ok resumed";
#endif
    }

    static void CancelStepLocked(string result)
    {
        if (stepWaiter != null)
        {
            stepWaiterResult = result;
            var waiter = stepWaiter;
            stepWaiter = null;
            waiter.Set();
        }
    }

    static string StepCommand(string raw)
    {
        int count;
        if (!int.TryParse(raw, NumberStyles.Integer, CultureInfo.InvariantCulture, out count)
            || count < 1 || count > 600)
        {
            return "err invalid_step";
        }
#if UNITY_2019_3_OR_NEWER
        var done = new ManualResetEventSlim(false);
        PerfCattleCaptureRunner.Enqueue(() =>
        {
            lock (pauseLock)
            {
                if (!loopTickInstalled || !gamePaused)
                {
                    stepWaiterResult = "err not_paused";
                    done.Set();
                    return;
                }
                if (stepFramesRemaining > 0 || stepWaiter != null)
                {
                    stepWaiterResult = "err step_in_progress";
                    done.Set();
                    return;
                }
                stepFramesRemaining = count;
                stepJustStarted = true;
                stepWaiter = done;
                PlayerLoop.SetPlayerLoop(baseLoop);
            }
        });
        if (!done.Wait(10000))
        {
            PerfCattleCaptureRunner.Enqueue(() =>
            {
                lock (pauseLock)
                {
                    if (stepWaiter == done)
                    {
                        stepWaiter = null;
                        stepWaiterResult = "err step_timeout";
                        stepFramesRemaining = 0;
                        stepJustStarted = false;
                        PlayerLoop.SetPlayerLoop(pausedLoop);
                    }
                }
            });
            return "err step_timeout";
        }
        lock (pauseLock)
        {
            return stepWaiterResult ?? "ok " + count.ToString(CultureInfo.InvariantCulture);
        }
#else
        return "err pause_unsupported";
#endif
    }

    // Called from the custom end-of-frame PlayerLoop delegate. It keeps
    // running while gameplay updates are filtered out, so resume/step commands
    // and helper snapshots still work during a paused capture.
    internal static void PlayerLoopTick()
    {
        PerfCattleCaptureRunner.Tick();
        TickStepState();
    }

    static void TickStepState()
    {
#if UNITY_2019_3_OR_NEWER
        ManualResetEventSlim waiter = null;
        lock (pauseLock)
        {
            if (stepFramesRemaining <= 0) return;
            if (stepJustStarted)
            {
                stepJustStarted = false;
                return;
            }
            stepFramesRemaining--;
            if (stepFramesRemaining > 0) return;
            if (gamePaused)
            {
                PlayerLoop.SetPlayerLoop(pausedLoop);
            }
            stepWaiterResult = "ok step";
            waiter = stepWaiter;
            stepWaiter = null;
        }
        if (waiter != null) waiter.Set();
#endif
    }

#if UNITY_2019_3_OR_NEWER
    static bool EnsurePlayerLoopInstalled()
    {
        if (loopTickInstalled) return true;
        try
        {
            PlayerLoopSystem loop = PlayerLoop.GetCurrentPlayerLoop();
            if (loop.subSystemList == null) return false;
            var systems = new List<PlayerLoopSystem>(loop.subSystemList);
            bool present = false;
            for (int i = 0; i < systems.Count; i++)
            {
                if (systems[i].type == typeof(PerfCattlePlayerLoopTick))
                {
                    present = true;
                    break;
                }
            }
            if (!present)
            {
                systems.Add(new PlayerLoopSystem
                {
                    type = typeof(PerfCattlePlayerLoopTick),
                    updateDelegate = PlayerLoopTick,
                });
                loop.subSystemList = systems.ToArray();
            }
            baseLoop = loop;
            pausedLoop = FilterPausedLoop(loop);
            loopTickInstalled = true;
            PlayerLoop.SetPlayerLoop(baseLoop);
            return true;
        }
        catch (Exception e)
        {
            Debug.LogWarning("[PerfCattle] PlayerLoop pause unavailable: " + e.Message);
            return false;
        }
    }

    static bool IsPausedBlocked(Type type)
    {
        if (type == null) return false;
        string full = type.FullName ?? type.Name;
        if (PausedBlockedPhases.Contains(full)) return true;
        return PausedBlockedSystems.Contains(type.Name);
    }

    static PlayerLoopSystem FilterPausedLoop(PlayerLoopSystem system)
    {
        PlayerLoopSystem copy = system;
        if (system.subSystemList != null)
        {
            var kept = new List<PlayerLoopSystem>();
            for (int i = 0; i < system.subSystemList.Length; i++)
            {
                PlayerLoopSystem child = system.subSystemList[i];
                if (IsPausedBlocked(child.type)) continue;
                kept.Add(FilterPausedLoop(child));
            }
            copy.subSystemList = kept.ToArray();
        }
        return copy;
    }
#endif

    internal static void RestorePlayerLoopOnQuit()
    {
#if UNITY_2019_3_OR_NEWER
        try
        {
            if (loopTickInstalled)
            {
                PlayerLoop.SetPlayerLoop(baseLoop);
                loopTickInstalled = false;
            }
        }
        catch (Exception) { }
#endif
    }

    static string Argument(string[] parts, string fallback)
    {
        return parts.Length > 1 && parts[1].Trim().Length > 0 ? parts[1].Trim() : fallback;
    }

    static bool ParseSnapshotArgs(string raw, out string name, out int flags)
    {
        name = "memory";
        flags = SnapshotDefaultFlags;
        string[] tokens = (raw ?? "").Split(new[] { ' ' }, StringSplitOptions.RemoveEmptyEntries);
        if (tokens.Length == 0) return true;
        name = tokens[0];
        if (tokens.Length == 1) return true;
        int parsed;
        if (!int.TryParse(tokens[1], NumberStyles.Integer, CultureInfo.InvariantCulture, out parsed))
            return false;
        // CaptureFlags currently uses bits 0..4.
        if (parsed < 0 || parsed > 31) return false;
        flags = parsed;
        return true;
    }

    static string RotateLog(string name)
    {
        string path = Path.Combine(captureDir, name + ".raw");
        Profiler.logFile = path;
        Profiler.enableBinaryLog = true;
        Profiler.enabled = true;
        return path;
    }

    static string RotateLogOnMainThread(string name)
    {
        // Profiler state belongs to the main thread; start and stop must use
        // the same path or the switch can race the render loop.
        string result = null;
        var done = new ManualResetEventSlim(false);
        PerfCattleCaptureRunner.Enqueue(() =>
        {
            try { result = RotateLog(name); }
            catch (Exception e) { result = "err " + Token(e.GetType().Name); }
            finally { done.Set(); }
        });
        if (!done.Wait(3000))
        {
            return "err start_timeout";
        }
        return result;
    }

    static void TakeSnapshot(string name, int flags, StreamWriter writer)
    {
        // New-format snapshots use the .snap extension. TakeSnapshot lives in
        // UnityEngine.CoreModule (Unity.Profiling.Memory on 2022.2+), not in
        // the Memory Profiler editor package; it is async and must be invoked
        // on the main thread.
        string path = Path.Combine(captureDir, name + ".snap");
        writer.WriteLine("started " + path);

        var done = new ManualResetEventSlim(false);
        Action<string, bool> finished = (snapshotPath, ok) =>
        {
            try { writer.WriteLine(ok ? "ok " + snapshotPath : "err snapshot_failed"); }
            catch (Exception) { }
            finally { done.Set(); }
        };

#if UNITY_2022_2_OR_NEWER
        PerfCattleCaptureRunner.Enqueue(() =>
        {
            try
            {
                Unity.Profiling.Memory.MemoryProfiler.TakeSnapshot(
                    path, finished, (Unity.Profiling.Memory.CaptureFlags)flags);
            }
            catch (Exception e)
            {
                Exception inner = e.InnerException ?? e;
                try { writer.WriteLine("err " + Token(inner.GetType().Name)); }
                catch (Exception) { }
                done.Set();
            }
        });
#else
        MethodInfo method = FindSnapshotMethod();
        if (method == null)
        {
            writer.WriteLine("err memoryprofiler_not_installed");
            return;
        }
        object[] args = BuildSnapshotArgs(method, path, finished, flags);
        PerfCattleCaptureRunner.Enqueue(() =>
        {
            try { method.Invoke(null, args); }
            catch (Exception e)
            {
                Exception inner = e.InnerException ?? e;
                try { writer.WriteLine("err " + Token(inner.GetType().Name)); }
                catch (Exception) { }
                done.Set();
            }
        });
#endif

        if (!done.Wait(TimeSpan.FromSeconds(300)))
        {
            try { writer.WriteLine("err snapshot_timeout"); }
            catch (Exception) { }
        }
    }

#if !UNITY_2022_2_OR_NEWER
    static bool IsSnapshotMethod(MethodInfo method)
    {
        if (method.Name != "TakeSnapshot") return false;
        if (!method.IsPublic || !method.IsStatic) return false;
        var parameters = method.GetParameters();
        // Skip the 4-argument overload that also takes a screenshot callback.
        if (parameters.Length < 2 || parameters.Length > 3) return false;
        if (parameters[0].ParameterType != typeof(string)) return false;
        return typeof(Delegate).IsAssignableFrom(parameters[1].ParameterType);
    }

    static MethodInfo FindSnapshotMethod()
    {
        string[] typeNames = new[]
        {
            "Unity.Profiling.Memory.MemoryProfiler",
            "UnityEngine.Profiling.Memory.Experimental.MemoryProfiler",
            "Unity.MemoryProfiler.MemoryProfiler",
        };
        MethodInfo best = null;
        int bestScore = -1;
        foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
        {
            for (int i = 0; i < typeNames.Length; i++)
            {
                var type = assembly.GetType(typeNames[i], false);
                if (type == null) continue;
                foreach (var method in type.GetMethods(BindingFlags.Public | BindingFlags.Static))
                {
                    if (!IsSnapshotMethod(method)) continue;
                    var parameters = method.GetParameters();
                    int score = parameters.Length == 3
                        ? (parameters[2].ParameterType.IsEnum ? 3 : 1)
                        : 2;
                    if (score > bestScore)
                    {
                        best = method;
                        bestScore = score;
                    }
                }
            }
        }
        return best;
    }

    static object[] BuildSnapshotArgs(MethodInfo method, string path,
                                      Action<string, bool> finished, int flags)
    {
        var parameters = method.GetParameters();
        if (parameters.Length < 3)
        {
            return new object[] { path, finished };
        }
        Type flagType = parameters[2].ParameterType;
        object flagValue;
        if (flagType.IsEnum)
        {
            flagValue = Enum.ToObject(flagType, flags);
        }
        else if (flagType == typeof(bool))
        {
            // Very old overloads took a bool for captureAllocCallstacks.
            flagValue = (flags & 12) != 0;
        }
        else
        {
            flagValue = Convert.ChangeType(flags, flagType, CultureInfo.InvariantCulture);
        }
        return new object[] { path, finished, flagValue };
    }
#endif

    static void DisableProfilerOnMainThread()
    {
        var done = new ManualResetEventSlim(false);
        PerfCattleCaptureRunner.Enqueue(() => { DisableProfiler(); done.Set(); });
        done.Wait(2000);
    }

    internal static void DisableProfiler()
    {
        try
        {
            Profiler.enableBinaryLog = false;
            Profiler.enabled = false;
            Profiler.logFile = string.Empty;
        }
        catch (Exception e) { Debug.LogWarning("[PerfCattle] disable profiler failed: " + e.Message); }
    }

    static void WriteInfo()
    {
        string json = "{\n"
            + "  \"unity_version\": \"" + Json(Application.unityVersion) + "\",\n"
            + "  \"product_name\": \"" + Json(Application.productName) + "\",\n"
            + "  \"company_name\": \"" + Json(Application.companyName) + "\",\n"
            + "  \"platform\": \"" + Json(Application.platform.ToString()) + "\",\n"
            + "  \"debug_build\": " + (Debug.isDebugBuild ? "true" : "false") + ",\n"
            + "  \"started_at\": \"" + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + "\"\n"
            + "}\n";
        File.WriteAllText(Path.Combine(captureDir, "info.json"), json);
    }

    static string Json(string value)
    {
        if (string.IsNullOrEmpty(value)) return string.Empty;
        return value.Replace("\\", "\\\\").Replace("\"", "\\\"")
                    .Replace("\r", " ").Replace("\n", " ");
    }

    static string Token(string value)
    {
        if (string.IsNullOrEmpty(value)) return "-";
        return value.Replace(' ', '_').Replace('\r', '_').Replace('\n', '_');
    }
}

// Live Unity performance counters for the PerfCattle game panel.
//
// Sampling runs on the main thread (PerfCattleCaptureRunner.Update -> Tick) and
// caches one JSON snapshot that the command thread can read at any time.
// ProfilerRecorder needs Unity 2019.3+; older versions keep answering stats
// with an explicit "unsupported_unity_version" reason instead of failing.
#if UNITY_2019_3_OR_NEWER
internal static class PerfCattleGameStats
{
    sealed class Metric
    {
        public string Key;
        public string Kind;
        public string[] Names;
        public ProfilerRecorder Recorder;
        public string MatchedName;
        public int Attempts;
        public float NextAttempt;

        public bool Valid { get { return Recorder.Valid; } }
    }

    const int MaxAttempts = 30;
    const float RetryInterval = 2f;
    const float SampleInterval = 0.5f;

    static readonly Metric[] Metrics = new Metric[]
    {
        New("cpu_frame_ms", "ns", "CPU Main Thread Frame Time", "PlayerLoop"),
        New("render_frame_ms", "ns", "CPU Render Thread Frame Time"),
        New("cpu_total_ms", "ns", "CPU Total Frame Time"),
        New("gpu_frame_ms", "ns", "GPU Frame Time"),
        New("draw_calls", "count", "Draw Calls Count", "Draw Calls"),
        New("setpass_calls", "count", "SetPass Calls Count", "SetPass Calls"),
        New("static_batches", "count", "Static Batches Count"),
        New("dynamic_batches", "count", "Dynamic Batches Count"),
        New("instanced_batches", "count", "Instanced Batches Count"),
        New("static_batched_draws", "count", "Static Batched Draw Calls Count"),
        New("dynamic_batched_draws", "count", "Dynamic Batched Draw Calls Count"),
        New("instanced_batched_draws", "count", "Instanced Batched Draw Calls Count"),
        New("batches", "count", "Batches Count", "Batches"),
        New("triangles", "count", "Triangles Count", "Triangles"),
        New("vertices", "count", "Vertices Count", "Vertices"),
        New("shadow_casters", "count", "Shadow Casters Count", "Shadow Casters"),
        New("render_textures", "count", "Render Textures Count"),
        New("render_textures_mb", "bytes_mb", "Render Textures Bytes"),
        New("render_textures_changes", "count", "Render Textures Changes Count"),
        New("used_buffers", "count", "Used Buffers Count"),
        New("used_buffers_mb", "bytes_mb", "Used Buffers Bytes"),
        New("vertex_upload", "count", "Vertex Buffer Upload In Frame Count"),
        New("vertex_upload_kb", "bytes_kb", "Vertex Buffer Upload In Frame Bytes"),
        New("index_upload", "count", "Index Buffer Upload In Frame Count"),
        New("index_upload_kb", "bytes_kb", "Index Buffer Upload In Frame Bytes"),
        New("gc_alloc_kb", "bytes_kb", "GC Allocated In Frame", "GC Alloc In Frame"),
        New("used_memory_mb", "bytes_mb", "Total Used Memory"),
        New("gc_used_memory_mb", "bytes_mb", "GC Used Memory"),
    };

    static bool started;
    static float nextSample;
    static volatile string snapshot = "{\"available\":false,\"reason\":\"not_started\"}";

    internal static string Snapshot { get { return snapshot; } }

    static Metric New(string key, string kind, params string[] names)
    {
        return new Metric { Key = key, Kind = kind, Names = names };
    }

    internal static void Tick()
    {
        float now = Time.unscaledTime;
        if (!started)
        {
            started = true;
            Initialize(now);
        }
        RetryMissing(now);
        if (now < nextSample) return;
        nextSample = now + SampleInterval;
        Sample();
    }

    static void Initialize(float now)
    {
        for (int i = 0; i < Metrics.Length; i++)
        {
            TryCreate(Metrics[i], now);
        }
    }

    static void RetryMissing(float now)
    {
        for (int i = 0; i < Metrics.Length; i++)
        {
            Metric metric = Metrics[i];
            if (metric.Valid || metric.Attempts >= MaxAttempts) continue;
            if (now < metric.NextAttempt) continue;
            TryCreate(metric, now);
        }
    }

    static void TryCreate(Metric metric, float now)
    {
        metric.Attempts++;
        metric.NextAttempt = now + RetryInterval;
        for (int i = 0; i < metric.Names.Length; i++)
        {
            string name = metric.Names[i];
            try
            {
                ProfilerRecorder recorder = new ProfilerRecorder(
                    name, 1, ProfilerRecorderOptions.Default | ProfilerRecorderOptions.StartImmediately);
                if (recorder.Valid)
                {
                    metric.Recorder = recorder;
                    metric.MatchedName = name;
                    return;
                }
                recorder.Dispose();
            }
            catch (Exception)
            {
                // Marker is missing on this Unity version; try the next alias.
            }
        }
    }

    static void Sample()
    {
        var sb = new StringBuilder(768);
        int valid = 0;
        sb.Append("{\"available\":");
        // First pass only counts so an empty recorder set reports a stable reason.
        for (int i = 0; i < Metrics.Length; i++)
        {
            if (Metrics[i].Valid) valid++;
        }
        if (valid == 0)
        {
            snapshot = "{\"available\":false,\"reason\":\"no_markers\",\"debug_build\":"
                       + (Debug.isDebugBuild ? "true" : "false") + "}";
            return;
        }

        sb.Append("true,\"debug_build\":");
        sb.Append(Debug.isDebugBuild ? "true" : "false");
        sb.Append(",\"frame\":").Append(Time.frameCount);
        sb.Append(",\"values\":{");
        bool first = true;
        for (int i = 0; i < Metrics.Length; i++)
        {
            Metric metric = Metrics[i];
            if (!metric.Valid) continue;
            long raw;
            try { raw = metric.Recorder.LastValue; }
            catch (Exception) { continue; }
            double value = Normalize(metric.Kind, raw);
            if (double.IsNaN(value) || double.IsInfinity(value)) continue;
            if (!first) sb.Append(',');
            first = false;
            sb.Append('"').Append(metric.Key).Append("\":");
            sb.Append(value.ToString("0.##", CultureInfo.InvariantCulture));
        }
        sb.Append("},\"markers\":{");
        first = true;
        for (int i = 0; i < Metrics.Length; i++)
        {
            Metric metric = Metrics[i];
            if (!metric.Valid || string.IsNullOrEmpty(metric.MatchedName)) continue;
            if (!first) sb.Append(',');
            first = false;
            sb.Append('"').Append(metric.Key).Append("\":\"");
            sb.Append(metric.MatchedName.Replace("\"", "")).Append('"');
        }
        sb.Append("},\"missing\":[");
        first = true;
        for (int i = 0; i < Metrics.Length; i++)
        {
            if (Metrics[i].Valid) continue;
            if (!first) sb.Append(',');
            first = false;
            sb.Append('"').Append(Metrics[i].Key).Append('"');
        }
        sb.Append("]}");
        snapshot = sb.ToString();
    }

    static double Normalize(string kind, long raw)
    {
        if (kind == "ns") return raw / 1000000.0;          // nanoseconds -> ms
        if (kind == "bytes_kb") return raw / 1024.0;      // bytes -> KB
        if (kind == "bytes_mb") return raw / 1048576.0;   // bytes -> MB
        return raw;
    }
}
#else
internal static class PerfCattleGameStats
{
    internal static string Snapshot
    {
        get { return "{\"available\":false,\"reason\":\"unsupported_unity_version\"}"; }
    }

    internal static void Tick() { }
}
#endif
