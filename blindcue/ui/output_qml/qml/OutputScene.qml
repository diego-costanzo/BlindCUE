import QtQuick
import QtMultimedia
import QtQuick.Effects
import BlindCue 1.0

Rectangle {
    id: root
    color: "#000000"
    width: 1280
    height: 720

    component XfadeGhost: Item {
        id: ghostRoot
        required property int layerIndex
        required property var layerBridge

        objectName: "xfadeGhostL" + layerIndex
        x: layerBridge.xfadeSliceX
        y: layerBridge.xfadeSliceY
        width: layerBridge.xfadeSliceW
        height: layerBridge.xfadeSliceH
        visible: layerBridge.xfadeVisible
        opacity: layerBridge.xfadeOpacity
        clip: true

        transform: Matrix4x4 {
            matrix: ghostRoot.layerBridge.xfadeHomographyMatrix
        }

        Image {
            id: ghostMaskImg
            objectName: "xfadeMaskL" + ghostRoot.layerIndex
            width: ghostRoot.width
            height: ghostRoot.height
            source: ghostRoot.layerBridge.xfadeMaskUrl
            visible: false
            cache: false
            asynchronous: false
            smooth: true
            layer.enabled: ghostRoot.layerBridge.xfadeVisible
                && ghostRoot.width > 0 && ghostRoot.height > 0
                && ghostRoot.layerBridge.xfadeMaskEnabled
                && ghostRoot.layerBridge.xfadeMaskUrl !== ""
                && sceneBridge.isHardwareRhi
        }

        Item {
            id: ghostContent
            objectName: "xfadeContentL" + ghostRoot.layerIndex
            anchors.fill: parent
            layer.enabled: ghostRoot.layerBridge.xfadeVisible
                && ghostRoot.width > 0 && ghostRoot.height > 0
                && ghostRoot.layerBridge.xfadeMaskEnabled
                && ghostRoot.layerBridge.xfadeMaskUrl !== ""
                && sceneBridge.isHardwareRhi
            layer.effect: MultiEffect {
                maskEnabled: true
                maskSource: ghostMaskImg
            }

            VideoOutput {
                id: ghostVideo
                objectName: "xfadeVideoL" + ghostRoot.layerIndex
                x: ghostRoot.layerBridge.xfadeMediaX
                y: ghostRoot.layerBridge.xfadeMediaY
                width: ghostRoot.layerBridge.xfadeMediaW
                height: ghostRoot.layerBridge.xfadeMediaH
                visible: ghostRoot.layerBridge.xfadeVisible && ghostRoot.layerBridge.xfadeIsVideo
                opacity: ghostRoot.layerBridge.xfadeContentOpacity
                fillMode: ghostRoot.layerBridge.xfadeVideoStretch
                    ? VideoOutput.Stretch
                    : VideoOutput.PreserveAspectFit
                transform: Rotation {
                    origin.x: ghostRoot.layerBridge.xfadeRotOriginX
                    origin.y: ghostRoot.layerBridge.xfadeRotOriginY
                    angle: ghostRoot.layerBridge.xfadeRotationDeg
                }
            }

            Image {
                id: ghostImage
                objectName: "xfadeImageL" + ghostRoot.layerIndex
                x: ghostRoot.layerBridge.xfadeMediaX
                y: ghostRoot.layerBridge.xfadeMediaY
                width: ghostRoot.layerBridge.xfadeMediaW
                height: ghostRoot.layerBridge.xfadeMediaH
                visible: ghostRoot.layerBridge.xfadeVisible
                    && !ghostRoot.layerBridge.xfadeIsVideo
                    && source !== ""
                opacity: ghostRoot.layerBridge.xfadeContentOpacity
                source: ghostRoot.layerBridge.xfadeImageUrl
                fillMode: Image.Stretch
                cache: false
                asynchronous: false
                smooth: true
                transform: Rotation {
                    origin.x: ghostRoot.layerBridge.xfadeRotOriginX
                    origin.y: ghostRoot.layerBridge.xfadeRotOriginY
                    angle: ghostRoot.layerBridge.xfadeRotationDeg
                }
            }
        }
    }

    Item {
        id: stageCanvas
        objectName: "stageCanvas"
        width: sceneBridge.canvasWidth
        height: sceneBridge.canvasHeight
        anchors.centerIn: parent
        clip: true

        // Layer 0 — Failsafe Tappo / Projector alignment pattern
        Image {
            id: layer0Img
            objectName: "layer0Image"
            anchors.fill: parent
            z: -50
            source: sceneBridge.layer0Url
            visible: sceneBridge.layer0Visible && source !== ""
            fillMode: sceneBridge.layer0FillMode
            cache: false
            asynchronous: false
            smooth: true
        }

        // Layers 1..3 — Reusable Dual-Deck A/B + Static Image views
        LayerView {
            id: layer1View
            layerIndex: 1
            layerBridge: layer1Bridge
            z: 10
        }

        XfadeGhost {
            id: xfadeGhost1
            layerIndex: 1
            layerBridge: layer1Bridge
            z: 15
        }

        LayerView {
            id: layer2View
            layerIndex: 2
            layerBridge: layer2Bridge
            z: 20
        }

        XfadeGhost {
            id: xfadeGhost2
            layerIndex: 2
            layerBridge: layer2Bridge
            z: 25
        }

        LayerView {
            id: layer3View
            layerIndex: 3
            layerBridge: layer3Bridge
            z: 30
        }

        XfadeGhost {
            id: xfadeGhost3
            layerIndex: 3
            layerBridge: layer3Bridge
            z: 35
        }

        // Dedicated full-canvas Countdown Overlay — above Layer 3, isolated from PiP/keystone
        Image {
            id: countdownOverlay
            objectName: "countdownOverlay"
            anchors.fill: parent
            z: 100
            source: sceneBridge.countdownUrl
            visible: sceneBridge.countdownVisible && source !== ""
            opacity: sceneBridge.countdownOpacity
            fillMode: Image.PreserveAspectFit
            cache: false
            asynchronous: false
            smooth: true
        }

        CalibrationOverlay {
            id: calibrationOverlay
            objectName: "calibrationOverlay"
            anchors.fill: parent
            z: 10000
            visible: sceneBridge.calibrationOverlayActive
        }
    }
}
