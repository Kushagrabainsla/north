import { Navigate, Route, Routes, useLocation, useParams } from "react-router-dom";
import { Layout } from "./components";
import { Chat, Sessions } from "./pages/Chat";
import { Dashboard } from "./pages/Dashboard";
import { Approvals } from "./pages/Approvals";
import { ArtifactPage, Artifacts } from "./pages/Artifacts";
import { Memory } from "./pages/Memory";
import { SettingsPage } from "./pages/Settings";
import { READINESS_PATH, ReadinessPage } from "./readiness";
import { NewSkillPage, SkillPage, Skills } from "./pages/Skills";
import { SystemPage } from "./pages/System";
import { NewToolPage, ToolPage, Tools } from "./pages/Tools";
import { FlowPage, Flows, NewFlowPage } from "./pages/Flows";
import { Tasks } from "./pages/Tasks";
import { ViewPage, Views } from "./pages/Views";
import { DialogProvider } from "./dialog";
import { Setup } from "./pages/Setup";

/** Keeps the task when a bookmarked /work/<id> is followed to its new home. */
function WorkRedirect() {
  const { taskId } = useParams();
  return <Navigate to={`/tasks/${taskId}`} replace/>;
}

/** Approvals became the Inbox; old links keep their tab and the item they point at. */
function ApprovalsRedirect() {
  const { search } = useLocation();
  return <Navigate to={`/inbox${search}`} replace/>;
}

function SessionRedirect() {
  const { conversationId } = useParams();
  return <Navigate to={conversationId ? `/sessions/${conversationId}` : "/sessions"} replace/>;
}

export function App() {
  return <DialogProvider><Routes><Route element={<Layout/>}>
    <Route path="/" element={<Dashboard/>}/>
    <Route path="/sessions" element={<Sessions/>}/>
    <Route path="/sessions/:conversationId" element={<Chat/>}/>
    <Route path="/chat" element={<Navigate to="/sessions" replace/>}/>
    <Route path="/chat/:conversationId" element={<SessionRedirect/>}/>
    <Route path="/briefings" element={<Navigate to="/artifacts" replace/>}/>
    <Route path="/artifacts" element={<Artifacts/>}/>
    <Route path="/artifacts/:id" element={<ArtifactPage/>}/>
    <Route path="/schedule" element={<Navigate to="/flows" replace/>}/>
    <Route path="/inbox" element={<Approvals/>}/>
    <Route path="/approvals" element={<ApprovalsRedirect/>}/>
    <Route path="/memory" element={<Memory/>}/>
    {/* Each list's row opens the thing's own page; "+ New" is a page too. */}
    <Route path="/skills" element={<Skills/>}/>
    <Route path="/skills/new" element={<NewSkillPage/>}/>
    <Route path="/skills/:name" element={<SkillPage/>}/>
    <Route path="/flows" element={<Flows/>}/>
    <Route path="/flows/new" element={<NewFlowPage/>}/>
    <Route path="/flows/:name" element={<FlowPage/>}/>
    <Route path="/tools" element={<Tools/>}/>
    <Route path="/tools/new" element={<NewToolPage/>}/>
    <Route path="/tools/:name" element={<ToolPage/>}/>
    <Route path="/views" element={<Views/>}/>
    <Route path="/views/:viewId" element={<ViewPage/>}/>
    <Route path="/lights" element={<Navigate to="/views" replace/>}/>
    {/* Tasks and Activity were one thing described in two places. Merged, with
        the event stream a tab inside the task list rather than a page beside
        it. The old paths redirect: they are in muscle memory and in bookmarks,
        and the same courtesy is already paid to /briefings and /insights. */}
    <Route path="/tasks" element={<Tasks/>}/>
    <Route path="/tasks/:taskId" element={<Tasks/>}/>
    <Route path="/activity" element={<Navigate to="/tasks?view=everything" replace/>}/>
    <Route path="/work" element={<Navigate to="/tasks" replace/>}/>
    <Route path="/work/:taskId" element={<WorkRedirect/>}/>
    <Route path="/bootstrap" element={<Navigate to="/setup" replace/>}/>
    <Route path="/insights" element={<Navigate to="/system" replace/>}/>
    <Route path="/system" element={<SystemPage/>}/>
    <Route path="/settings" element={<SettingsPage/>}/>
    <Route path={READINESS_PATH} element={<ReadinessPage/>}/>
    <Route path="/setup" element={<Setup/>}/>
    <Route path="*" element={<Navigate to="/" replace/>}/>
  </Route></Routes></DialogProvider>;
}
