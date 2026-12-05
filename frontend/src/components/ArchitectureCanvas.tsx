import { useEffect, useMemo } from "react";
import ReactFlow, {
  Background,
  BackgroundVariant,
  Controls,
  MiniMap,
  MarkerType,
  ReactFlowProvider,
  useEdgesState,
  useNodesState,
  type Edge,
  type Node,
} from "reactflow";
import "reactflow/dist/style.css";

import ArchNode from "./ArchNode";
import type { GraphEdge, GraphNode } from "../lib/types";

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

  const mappedEdges = useMemo<Edge[]>(
    () =>
      graphEdges.map((edge) => {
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
    [graphEdges]
  );

  const [nodes, setNodes, onNodesChange] = useNodesState(mappedNodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState(mappedEdges);

  useEffect(() => {
    setNodes(mappedNodes);
  }, [mappedNodes, setNodes]);

  useEffect(() => {
    setEdges(mappedEdges);
  }, [mappedEdges, setEdges]);

  return (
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
