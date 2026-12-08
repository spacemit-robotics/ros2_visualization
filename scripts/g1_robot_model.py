#!/usr/bin/env python3
# Copyright 2026 SpacemiT (Hangzhou) Technology Co. Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Render SDK G1 meshes against existing body TF without publishing robot TF."""

import math
import os
from pathlib import Path
import xml.etree.ElementTree as ET

import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data
from sensor_msgs.msg import JointState
from visualization_msgs.msg import Marker, MarkerArray
import yaml


IDENTITY = ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))
BODY_FRAMES = frozenset(('pelvis', 'waist_yaw_link', 'waist_roll_link', 'torso_link'))
ROBOT_DIRECTORY = Path('application/native/humanoid_unitree_g1')


def find_sdk_root(configured=''):
    if configured:
        candidates = [Path(configured).expanduser()]
    else:
        candidates = []
        if os.environ.get('SDK_ROOT'):
            candidates.append(Path(os.environ['SDK_ROOT']).expanduser())
        candidates.extend((Path.home() / 'k3-sdk-ext/spacemit_robot',
                           Path.home() / 'spacemit_robot', Path.cwd()))
    for candidate in candidates:
        for root in (candidate, candidate / 'spacemit_robot'):
            if (root / ROBOT_DIRECTORY / 'resources/urdf/g1_29dof_rev_1_0.urdf').is_file():
                return root.resolve()
    raise FileNotFoundError(
        'G1 SDK model not found; set sdk_root to the spacemit_robot directory.')


def multiply(a, b):
    x, y, z, w = a
    u, v, s, t = b
    return (w*u + x*t + y*s - z*v, w*v - x*s + y*t + z*u,
            w*s + x*v - y*u + z*t, w*t - x*u - y*v - z*s)


def rotate(q, xyz):
    result = multiply(multiply(q, (*xyz, 0.0)), (-q[0], -q[1], -q[2], q[3]))
    return result[:3]


def compose(a, b):
    translated = rotate(a[1], b[0])
    return (tuple(x+y for x, y in zip(a[0], translated)), multiply(a[1], b[1]))


def vector(text, default):
    result = tuple(float(value) for value in text.split()) if text else default
    if len(result) != len(default) or not all(math.isfinite(value) for value in result):
        raise ValueError(f'Invalid model vector: {text}')
    return result


def origin(element):
    if element is None:
        return IDENTITY
    xyz = vector(element.get('xyz'), (0.0, 0.0, 0.0))
    roll, pitch, yaw = vector(element.get('rpy'), (0.0, 0.0, 0.0))
    rotation = (0.0, 0.0, 0.0, 1.0)
    for axis, angle in (((0, 0, 1), yaw), ((0, 1, 0), pitch), ((1, 0, 0), roll)):
        rotation = multiply(rotation, (*[value*math.sin(angle/2) for value in axis],
                                       math.cos(angle/2)))
    return xyz, rotation


class G1Model:
    def __init__(self, sdk_root):
        directory = Path(sdk_root) / ROBOT_DIRECTORY
        self.urdf_path = directory / 'resources/urdf/g1_29dof_rev_1_0.urdf'
        robot = ET.parse(self.urdf_path).getroot()
        configuration = yaml.safe_load((directory / 'config/g1.yaml').read_text())
        names = configuration['robot_base']['joint_names']
        positions = configuration['rl_policy']['onnx_infer']['policies']['stand']['rl_default_pos']
        if len(names) != len(positions) or not all(math.isfinite(value) for value in positions):
            raise ValueError('Invalid SDK stand joint configuration')
        self.positions = dict(zip(names, positions))
        self.parents = {}
        self.movable = set()
        self.limits = {}
        for joint in robot.findall('joint'):
            child = joint.find('child').get('link')
            self.parents[child] = joint
            if joint.get('type') not in ('fixed',):
                self.movable.add(joint.get('name'))
                limit = joint.find('limit')
                if limit is not None and joint.get('type') != 'continuous':
                    self.limits[joint.get('name')] = (
                        float(limit.get('lower')), float(limit.get('upper')))
        materials = {}
        for material in robot.iter('material'):
            color = material.find('color')
            if color is not None:
                materials[material.get('name')] = vector(color.get('rgba'), (0.7, 0.7, 0.7, 1.0))
        self.visuals = []
        for link in robot.findall('link'):
            for visual in link.findall('visual'):
                mesh = visual.find('geometry/mesh')
                if mesh is None:
                    raise ValueError(f'Expected SDK mesh visual for {link.get("name")}')
                filename = Path(mesh.get('filename'))
                candidates = (filename,) if filename.is_absolute() else (
                    self.urdf_path.parent / filename, self.urdf_path.parent.parent / filename)
                path = next((path.resolve() for path in candidates if path.is_file()), None)
                if path is None:
                    raise FileNotFoundError(f'G1 mesh not found: {filename}')
                material = visual.find('material')
                color = materials.get(material.get('name') if material is not None else '',
                                      (0.7, 0.7, 0.7, 1.0))
                self.visuals.append((link.get('name'), origin(visual.find('origin')),
                                     path.as_uri(), vector(mesh.get('scale'), (1.0, 1.0, 1.0)),
                                     color))
        # Validate every visual's kinematic chain before starting the ROS node.
        self.markers()

    def link_pose(self, link, cache):
        if link in cache:
            return cache[link]
        if link in BODY_FRAMES:
            cache[link] = (link, IDENTITY)
            return cache[link]
        joint = self.parents[link]
        anchor, parent_pose = self.link_pose(joint.find('parent').get('link'), cache)
        transform = origin(joint.find('origin'))
        name, kind = joint.get('name'), joint.get('type')
        position = self.positions.get(name, 0.0)
        if kind in ('revolute', 'continuous', 'prismatic'):
            axis_element = joint.find('axis')
            axis = vector(axis_element.get('xyz') if axis_element is not None else None,
                          (1.0, 0.0, 0.0))
            length = math.sqrt(sum(value*value for value in axis))
            if length < 1e-12:
                raise ValueError(f'Invalid joint axis: {name}')
            axis = tuple(value/length for value in axis)
            if kind == 'prismatic':
                motion = (tuple(value*position for value in axis), IDENTITY[1])
            else:
                motion = (IDENTITY[0], (*[value*math.sin(position/2) for value in axis],
                                       math.cos(position/2)))
            transform = compose(transform, motion)
        elif kind != 'fixed':
            raise ValueError(f'Unsupported G1 joint type: {kind}')
        cache[link] = (anchor, compose(parent_pose, transform))
        return cache[link]

    def update_joints(self, message):
        for name, position in zip(message.name, message.position):
            if name in self.movable and math.isfinite(position):
                if name in self.limits:
                    lower, upper = self.limits[name]
                    if not lower <= position <= upper:
                        continue
                self.positions[name] = position

    def markers(self):
        result = MarkerArray()
        cache = {}
        for ident, (link, visual_pose, mesh, scale, color) in enumerate(self.visuals):
            anchor, link_pose = self.link_pose(link, cache)
            xyz, rotation = compose(link_pose, visual_pose)
            marker = Marker()
            marker.header.frame_id = anchor
            # Stamp zero and frame_locked track the latest existing body TF,
            # including while bag playback is paused. No robot TF is published.
            marker.frame_locked = True
            marker.ns = 'g1_robot_model'
            marker.id = ident
            marker.type = Marker.MESH_RESOURCE
            marker.action = Marker.ADD
            marker.mesh_resource = mesh
            marker.mesh_use_embedded_materials = False
            marker.pose.position.x, marker.pose.position.y, marker.pose.position.z = xyz
            (marker.pose.orientation.x, marker.pose.orientation.y,
             marker.pose.orientation.z, marker.pose.orientation.w) = rotation
            marker.scale.x, marker.scale.y, marker.scale.z = scale
            marker.color.r, marker.color.g, marker.color.b, marker.color.a = color
            marker.lifetime.sec = 2
            result.markers.append(marker)
        return result


class G1RobotModel(Node):
    def __init__(self):
        super().__init__('g1_robot_model')
        root = find_sdk_root(self.declare_parameter('sdk_root', '').value)
        self.model = G1Model(root)
        topic = self.declare_parameter('joint_states_topic', '/joint_states').value
        qos = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.publisher = self.create_publisher(MarkerArray, '~/markers', qos)
        self.subscription = self.create_subscription(
            JointState, topic, self.model.update_joints, qos_profile_sensor_data)
        self.timer = self.create_timer(0.1, self.publish)
        self.publish()
        self.get_logger().info(
            f'G1 model: {self.model.urdf_path}; {len(self.model.visuals)} SDK meshes. '
            f'Body/waist follow existing TF; limbs use SDK stand pose or {topic}.')

    def publish(self):
        self.publisher.publish(self.model.markers())


def main():
    rclpy.init()
    node = None
    try:
        node = G1RobotModel()
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
