import { useEffect, useMemo, useState } from "react";
import { Box, FileCode, Filter, Package, Workflow } from "lucide-react";
import ReactFlow, {
  Background,
  BackgroundVariant,
  Controls,
  MiniMap,
  MarkerType,
  ReactFlowProvider,
  useReactFlow,
  useEdgesState,
  useNodesState,
  type Edge,
  type Node,
} from "reactflow";
import "reactflow/dist/style.css";

import ArchNode from "./ArchNode";
import type { GraphEdge, GraphNode } from "../lib/types";

const NODE_KIND_OPTIONS = [
  { kind: "file", label: "Files", Icon: FileCode },
  { kind: "module", label: "Modules", Icon: Package },
  { kind: "class", label: "Classes", Icon: Box },
  { kind: "function", label: "Functions", Icon: Workflow },
] as const;

type FilterableNodeKind = (typeof NODE_KIND_OPTIONS)[number]["kind"];
const ALL_NODE_KINDS = NODE_KIND_OPTIONS.map((option) => option.kind) as FilterableNodeKind[];

const nodeTypes = {
  file: ArchNode,
  class: ArchNode,
  function: ArchNode,
  module: ArchNode,
  default: ArchNode,
};

type Props = {
  graphNodes: GraphNode[];
  graphEdges: GraphEdge[];
  selectedPath: string | null;
  onSelectNode?: (node: GraphNode | null) => void;
};

function FlowCanvas({ graphNodes, graphEdges, selectedPath, onSelectNode }: Props) {
  const [visibleKinds, setVisibleKinds] = useState<Set<FilterableNodeKind>>(
    () => new Set(ALL_NODE_KINDS)
  );
  const { fitView } = useReactFlow();

  const kindCounts = useMemo(() => {
    const counts: Record<FilterableNodeKind, number> = {
      file: 0,
      module: 0,
      class: 0,
      function: 0,
    };
    graphNodes.forEach((node) => {
      const kind = String(node.data.kind || node.type || "").toLowerCase() as FilterableNodeKind;
      if (Object.prototype.hasOwnProperty.call(counts, kind)) counts[kind] += 1;
    });
    return counts;
  }, [graphNodes]);

  const mappedNodes = useMemo<Node[]>(
    () =>
      graphNodes.map((node) => ({
        ...node,
        type: node.type && node.type in nodeTypes ? node.type : "default",
        data: {
          ...node.data,
          highlighted: Boolean(
            selectedPath &&
              (node.data.path === selectedPath ||
                node.data.label === selectedPath ||
                String(node.id).includes(selectedPath))
          ),
        },
      })),
    [graphNodes, selectedPath]
  );

  const visibleNodes = useMemo(
    () =>
      mappedNodes.filter((node) => {
        const kind = String(node.data.kind || node.type || "").toLowerCase();
        return !ALL_NODE_KINDS.includes(kind as FilterableNodeKind) || visibleKinds.has(kind as FilterableNodeKind);
      }),
    [mappedNodes, visibleKinds]
  );

  const visibleNodeIds = useMemo(
    () => new Set(visibleNodes.map((node) => String(node.id))),
    [visibleNodes]
  );
  const visibleGraphEdges = useMemo(
    () => graphEdges.filter((edge) => visibleNodeIds.has(String(edge.source)) && visibleNodeIds.has(String(edge.target))),
    [graphEdges, visibleNodeIds]
  );

  const mappedEdges = useMemo<Edge[]>(
    () =>
      visibleGraphEdges.map((edge) => {
        const kind = String(edge.data?.kind || edge.label || "related").toLowerCase();
        const isImport = kind.includes("import");
        const isCall = kind.includes("call");
        const isInherits = kind.includes("inherit");

        let strokeColor = "var(--graph-edge)";
        let arrowColor = "var(--graph-edge)";

        if (isImport) {
          strokeColor = "var(--graph-import)";
          arrowColor = "var(--graph-import)";
        } else if (isCall) {
          strokeColor = "var(--graph-call)";
          arrowColor = "var(--graph-call)";
        } else if (isInherits) {
          strokeColor = "var(--graph-inherit)";
          arrowColor = "var(--graph-inherit)";
        }

        return {
          ...edge,
          animated: isImport || isCall,
          markerEnd: {
            type: MarkerType.ArrowClosed,
            color: arrowColor,
          },
          style: {
            stroke: strokeColor,
            strokeWidth: isImport || isCall || isInherits ? 1.6 : 1.2,
          },
          labelStyle: { fill: "var(--graph-label)", fontSize: 10, fontFamily: "var(--font-mono)" },
          labelBgStyle: { fill: "var(--graph-bg)", fillOpacity: 0.92 },
        };
      }),
    [visibleGraphEdges]
  );

  const [nodes, setNodes, onNodesChange] = useNodesState(visibleNodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState(mappedEdges);

  useEffect(() => {
    setNodes(visibleNodes);
    const frame = window.requestAnimationFrame(() => void fitView({ padding: 0.2 }));
    return () => window.cancelAnimationFrame(frame);
  }, [visibleNodes, setNodes, fitView]);

  useEffect(() => {
    setEdges(mappedEdges);
  }, [mappedEdges, setEdges]);

  return (
    <div className="graph-canvas-shell">
      <div className="graph-filter-toolbar" role="group" aria-label="Filter graph nodes">
        <span className="graph-filter-label"><Filter size={12} /> Show</span>
        <button
          type="button"
          className={`graph-filter-button ${visibleKinds.size === ALL_NODE_KINDS.length ? "active" : ""}`}
          aria-pressed={visibleKinds.size === ALL_NODE_KINDS.length}
          onClick={() => {
            setVisibleKinds(new Set(ALL_NODE_KINDS));
            onSelectNode?.(null);
          }}
        >
          All
        </button>
        {NODE_KIND_OPTIONS.map(({ kind, label, Icon }) => {
          const active = visibleKinds.has(kind);
          return (
            <button
              key={kind}
              type="button"
              className={`graph-filter-button ${active ? "active" : ""}`}
              aria-pressed={active}
              onClick={() => setVisibleKinds((current) => {
                const next = new Set(current);
                if (next.has(kind)) next.delete(kind);
                else next.add(kind);
                onSelectNode?.(null);
                return next;
              })}
              title={`${active ? "Hide" : "Show"} ${label.toLowerCase()}`}
            >
              <Icon size={12} /> {label} <span className="graph-filter-count">{kindCounts[kind]}</span>
            </button>
          );
        })}
      </div>
      <ReactFlow
        nodes={nodes}
        edges={edges}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        nodeTypes={nodeTypes}
        onNodeClick={(_, node) => onSelectNode?.(node as unknown as GraphNode)}
        onPaneClick={() => onSelectNode?.(null)}
        fitView
        fitViewOptions={{ padding: 0.2 }}
        minZoom={0.2}
        maxZoom={1.8}
        proOptions={{ hideAttribution: true }}
      >
        <Background variant={BackgroundVariant.Dots} gap={20} size={1} color="var(--graph-dot)" />
        <MiniMap
          pannable
          zoomable
          maskColor="var(--graph-mask)"
          nodeColor="var(--graph-edge)"
          style={{
            backgroundColor: "var(--bg-sidebar)",
            border: "1px solid var(--graph-control-border)",
            borderRadius: 10,
          }}
        />
        <Controls
          style={{
            border: "1px solid var(--graph-control-border)",
            borderRadius: 8,
            overflow: "hidden",
          }}
        />
      </ReactFlow>
    </div>
  );
}

export default function ArchitectureCanvas(props: Props) {
  return (
    <div style={{ height: "100%", width: "100%" }}>
      <ReactFlowProvider>
        <FlowCanvas {...props} />
      </ReactFlowProvider>
    </div>
  );
}
