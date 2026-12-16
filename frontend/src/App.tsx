import React, { useState, useEffect, useCallback } from 'react';
import { Navbar } from './components/Navbar';
import { Sidebar, NavTab } from './components/Sidebar';
import { DashboardView } from './components/DashboardView';
import { AnalyticsView } from './components/AnalyticsView';
import { TimetableView } from './components/TimetableView';
import { StudentsView } from './components/StudentsView';
import { AttendanceView } from './components/AttendanceView';
import { AcademicYearView } from './components/AcademicYearView';
import { GateCameraSettings } from './components/GateCameraSettings';
import { ProjectorView } from './components/ProjectorView';
import { useWebSocket } from './hooks/useWebSocket';
import { api } from './services/api';
import { LabSession, DashboardStatistics, LiveAttendanceEvent } from './types';

export function App() {
  const [isProjectorMode, setIsProjectorMode] = useState<boolean>(() => {
    if (typeof window === 'undefined') return false;
    return new URLSearchParams(window.location.search).get('display') === 'projector';
  });
  const [currentTab, setCurrentTab] = useState<NavTab>('dashboard');
  const [activeSession, setActiveSession] = useState<LabSession | null>(null);
  const [stats, setStats] = useState<DashboardStatistics | null>(null);
  const [recentEvents, setRecentEvents] = useState<LiveAttendanceEvent[]>([]);
  const [latestBannerEvent, setLatestBannerEvent] = useState<LiveAttendanceEvent | null>(null);

  // Hydrate today's real attendance entries from backend so Dashboard always shows
  // accurate student names & 12h PKT times (even after page refresh), never blank spoof rows.
  const loadTodayEntries = useCallback(async () => {
    try {
      const allRecords = await api.listAttendance();
      const todayKey = new Date().toDateString();
      const todayMapped: LiveAttendanceEvent[] = allRecords
        .filter((r) => {
          if (!r.student_name || (r.status !== 'PRESENT' && r.status !== 'LATE')) return false;
          const d = new Date(r.timestamp);
          return !Number.isNaN(d.getTime()) && d.toDateString() === todayKey;
        })
        .slice(0, 30)
        .map((r) => ({
          type: 'ATTENDANCE_RECORDED',
          record_id: r.id,
          student_id: r.student_id,
          student_name: r.student_name,
          roll_number: r.roll_number,
          session_id: r.session_id,
          status: r.status,
          confidence: r.confidence_score,
          timestamp: r.timestamp,
        }));

      setRecentEvents((prev) => {
        // Preserve class_name / subject_name from live WS events if already present
        const byId = new Map<string, LiveAttendanceEvent>();
        for (const item of todayMapped) {
          const key = item.record_id || `${item.student_id}-${item.session_id}`;
          byId.set(key, item);
        }
        for (const item of prev) {
          if (item.type !== 'ATTENDANCE_RECORDED' || !item.student_name) continue;
          const key = item.record_id || `${item.student_id}-${item.session_id}`;
          const existing = byId.get(key);
          if (existing) {
            byId.set(key, {
              ...existing,
              class_name: existing.class_name || item.class_name,
              subject_name: existing.subject_name || item.subject_name,
            });
          }
        }
        return Array.from(byId.values())
          .sort((a, b) => new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime())
          .slice(0, 30);
      });
    } catch (err) {
      console.debug('Failed loading today gate entries:', err);
    }
  }, []);

  const isPollingRef = React.useRef(false);

  // Periodic Telemetry Polling (Every 5 seconds, non-overlapping, skipped in Projector mode)
  const pollTelemetry = useCallback(async () => {
    if (isProjectorMode || isPollingRef.current) return;
    isPollingRef.current = true;
    try {
      const [sess, s] = await Promise.all([
        api.getActiveSession().catch(() => null),
        api.getDashboardStatistics().catch(() => null),
      ]);
      setActiveSession(sess);
      if (s) setStats(s);
    } catch (err) {
      console.debug('Telemetry poll error:', err);
    } finally {
      isPollingRef.current = false;
    }
  }, [isProjectorMode]);

  useEffect(() => {
    if (isProjectorMode) return;
    pollTelemetry();
    if (currentTab === 'dashboard') {
      loadTodayEntries();
    }
    const interval = setInterval(() => {
      pollTelemetry();
      if (currentTab === 'dashboard') {
        loadTodayEntries();
      }
    }, 5000);
    return () => clearInterval(interval);
  }, [pollTelemetry, loadTodayEntries, isProjectorMode, currentTab]);

  // WebSocket event handler for real-time live events
  const handleLiveEvent = useCallback((event: LiveAttendanceEvent) => {
    // Always show latest alert (including SPOOF_ALERT & ATTENDANCE_RECORDED) in the top banner
    setLatestBannerEvent(event);

    // ONLY push real student attendance entries into the Recent Gate Entries list
    // and only refresh stats/session on real attendance events (not spoof spam)
    if (event.type === 'ATTENDANCE_RECORDED' && event.student_name) {
      setRecentEvents((prev) => {
        const key = event.record_id || `${event.student_id}-${event.session_id}`;
        const filtered = prev.filter(
          (item) => (item.record_id || `${item.student_id}-${item.session_id}`) !== key
        );
        return [event, ...filtered].slice(0, 30);
      });
      api.getDashboardStatistics().then(setStats).catch(() => {});
      api.getActiveSession().then(setActiveSession).catch(() => {});
    }
  }, []);

  const { isConnected: isWsConnected } = useWebSocket(handleLiveEvent, !isProjectorMode);

  if (isProjectorMode) {
    return (
      <ProjectorView
        onExitProjector={() => {
          const url = new URL(window.location.href);
          url.searchParams.delete('display');
          window.history.replaceState({}, '', url.toString());
          setIsProjectorMode(false);
        }}
      />
    );
  }

  return (
    <div className="flex flex-col min-h-screen bg-stone-50 text-stone-800">
      {/* Top Header (No Login / Signup) */}
      <Navbar
        activeSession={activeSession}
        cameraHealth={stats?.camera_health}
        isWsConnected={isWsConnected}
        onOpenProjector={() => setIsProjectorMode(true)}
      />

      {/* Main Content Area with Sidebar */}
      <div className="flex flex-1 overflow-hidden">
        <Sidebar currentTab={currentTab} onSelectTab={setCurrentTab} />

        <main className="flex-1 overflow-y-auto p-6 bg-stone-50">
          {currentTab === 'dashboard' && (
            <DashboardView
              stats={stats}
              recentEvents={recentEvents}
              latestBannerEvent={latestBannerEvent}
              activeSession={activeSession}
              onRefresh={() => {
                pollTelemetry();
                loadTodayEntries();
              }}
            />
          )}

          {currentTab === 'analytics' && <AnalyticsView />}

          {currentTab === 'timetable' && <TimetableView />}

          {currentTab === 'attendance' && <AttendanceView />}

          {currentTab === 'students' && <StudentsView />}

          {currentTab === 'academic' && <AcademicYearView />}

          {currentTab === 'camera' && (
            <GateCameraSettings
              cameraHealth={stats?.camera_health}
              onRefresh={pollTelemetry}
            />
          )}
        </main>
      </div>
    </div>
  );
}

export default App;
